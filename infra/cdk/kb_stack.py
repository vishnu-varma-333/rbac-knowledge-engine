"""The whole deployment in one stack. It has been synthesized and tested, never deployed.

Public: the load balancer only. Everything else has no public address, and each security
group lists who may reach it. See README.md for what each choice costs and leaves out.
"""

from pathlib import Path

import jsii
from aws_cdk import (
    CfnOutput,
    CfnParameter,
    Duration,
    IgnoreMode,
    RemovalPolicy,
    Size,
    Stack,
)
from aws_cdk import aws_backup as backup
from aws_cdk import aws_cloudwatch as cloudwatch
from aws_cdk import aws_ec2 as ec2
from aws_cdk import aws_ecr_assets as ecr_assets
from aws_cdk import aws_ecs as ecs
from aws_cdk import aws_elasticloadbalancingv2 as elb
from aws_cdk import aws_events as events
from aws_cdk import aws_iam as iam
from aws_cdk import aws_logs as logs
from aws_cdk import aws_rds as rds
from aws_cdk import aws_s3 as s3
from aws_cdk import aws_secretsmanager as secrets
from aws_cdk import aws_servicediscovery as discovery
from aws_cdk import aws_sqs as sqs
from constructs import Construct

ROOT = Path(__file__).resolve().parents[2]
NAMESPACE = "kb.internal"
COLLECTION = "kb_chunks"
DATA_PATH = "/var/lib/qdrant-data"
OPENFGA_IMAGE = (
    "openfga/openfga:v1.23.1@"
    "sha256:f13741663ffebe9ad606fe9f6ed8b38120f55555cf91cdc6e7f322f642517f54"
)
QDRANT_IMAGE = (
    "qdrant/qdrant:v1.21.0@sha256:2cbc4543e574deb7df55e41eea0acfe577765ed5c3eebd850e9b6000466aeb23"
)
API_PATHS = ("/query", "/acl", "/audit", "/admin/access", "/documents*")
"""What the balancer forwards to the API. At most five per rule."""
BODY_EXPIRY_DAYS = 30
"""A message can wait 4 days, then 14 more as a new one in the dead-letter queue."""

HTTPS, API_PORT, MCP_PORT, OPENFGA_PORT, QDRANT_PORT, POSTGRES_PORT = (
    443,
    8000,
    8001,
    8080,
    6333,
    5432,
)


@jsii.implements(ec2.IMachineImage)
class PinnedImage:
    """An AMI id given at deploy time: a "latest" image would replace the host one day."""

    def __init__(self, image_id: str) -> None:
        self._image_id = image_id

    def get_image(self, scope: Construct) -> ec2.MachineImageConfig:
        return ec2.MachineImageConfig(
            image_id=self._image_id,
            os_type=ec2.OperatingSystemType.LINUX,
            user_data=ec2.UserData.for_linux(),
        )


class KnowledgeStack(Stack):
    def __init__(
        self,
        scope: Construct,
        construct_id: str,
        *,
        openfga_store_id: str | None = None,
        openfga_model_id: str | None = None,
    ) -> None:
        super().__init__(scope, construct_id)
        # The store and model are created in the running OpenFGA, after the first deploy.
        # Until their ids are given, the services that need them have no tasks.
        ready = bool(openfga_store_id and openfga_model_id)
        count = 1 if ready else 0

        certificate = self._parameter("CertificateArn", "ACM certificate for the public name.")
        jwks = self._parameter("JwksUrl", "https URL of the identity provider's signing keys.")
        issuer = self._parameter("JwtIssuer", "The issuer the tokens carry.")
        mcp_url = self._parameter("McpResourceUrl", "Public URL of MCP: https://<name>/mcp")
        qdrant_ami = CfnParameter(
            self,
            "QdrantAmiId",
            type="AWS::EC2::Image::Id",
            description="ECS-optimized Amazon Linux 2023 arm64 AMI, pinned (see README).",
        )

        # --- Network ---
        vpc = ec2.Vpc(
            self,
            "Vpc",
            max_azs=2,
            nat_gateways=1,
            subnet_configuration=[
                ec2.SubnetConfiguration(name="public", subnet_type=ec2.SubnetType.PUBLIC),
                ec2.SubnetConfiguration(name="app", subnet_type=ec2.SubnetType.PRIVATE_WITH_EGRESS),
                ec2.SubnetConfiguration(name="data", subnet_type=ec2.SubnetType.PRIVATE_ISOLATED),
            ],
            gateway_endpoints={
                "S3": ec2.GatewayVpcEndpointOptions(service=ec2.GatewayVpcEndpointAwsService.S3)
            },
        )

        def group(name: str, description: str) -> ec2.SecurityGroup:
            return ec2.SecurityGroup(
                self, name, vpc=vpc, description=description, allow_all_outbound=False
            )

        alb_sg = group("AlbSg", "Load balancer")
        api_sg = group("ApiSg", "API tasks")
        mcp_sg = group("McpSg", "MCP tasks")
        ingest_sg = group("IngestSg", "Ingest worker tasks")
        acl_sg = group("AclSg", "ACL worker tasks")
        openfga_sg = group("OpenFgaSg", "OpenFGA tasks")
        qdrant_sg = group("QdrantSg", "Qdrant task interface")
        host_sg = group("QdrantHostSg", "Qdrant EC2 host")
        db_sg = group("DbSg", "PostgreSQL")

        def allow(source: ec2.SecurityGroup, target: ec2.SecurityGroup, port: int) -> None:
            source.connections.allow_to(target, ec2.Port.tcp(port))

        allow(alb_sg, api_sg, API_PORT)
        allow(alb_sg, mcp_sg, MCP_PORT)
        for caller in (api_sg, mcp_sg, ingest_sg, acl_sg):
            allow(caller, openfga_sg, OPENFGA_PORT)
        for caller in (api_sg, mcp_sg, ingest_sg):
            allow(caller, qdrant_sg, QDRANT_PORT)
        for caller in (api_sg, mcp_sg, ingest_sg, acl_sg, openfga_sg):
            allow(caller, db_sg, POSTGRES_PORT)
        # Image pulls, secrets, logs and AWS APIs; for the API also the key server and the
        # model provider. Qdrant's own interface has no way out: its host does the pulling.
        for sg in (api_sg, mcp_sg, ingest_sg, acl_sg, openfga_sg, host_sg):
            sg.add_egress_rule(ec2.Peer.any_ipv4(), ec2.Port.tcp(HTTPS), "HTTPS out")

        # --- Data ---
        database = rds.DatabaseInstance(
            self,
            "Postgres",
            engine=rds.DatabaseInstanceEngine.postgres(version=rds.PostgresEngineVersion.VER_16),
            instance_type=ec2.InstanceType("t4g.small"),
            vpc=vpc,
            vpc_subnets=ec2.SubnetSelection(subnet_type=ec2.SubnetType.PRIVATE_ISOLATED),
            security_groups=[db_sg],
            credentials=rds.Credentials.from_generated_secret("kb"),
            database_name="openfga",  # the application creates its own database
            allocated_storage=20,
            max_allocated_storage=100,
            storage_type=rds.StorageType.GP3,
            storage_encrypted=True,
            publicly_accessible=False,
            multi_az=False,
            backup_retention=Duration.days(7),
            deletion_protection=True,
            removal_policy=RemovalPolicy.SNAPSHOT,
        )
        assert database.secret is not None  # noqa: S101 - generated above

        bodies = s3.Bucket(
            self,
            "IngestBodies",
            block_public_access=s3.BlockPublicAccess.BLOCK_ALL,
            encryption=s3.BucketEncryption.S3_MANAGED,
            enforce_ssl=True,
            lifecycle_rules=[
                s3.LifecycleRule(
                    expiration=Duration.days(BODY_EXPIRY_DAYS),
                    abort_incomplete_multipart_upload_after=Duration.days(1),
                )
            ],
        )
        dead_letters = sqs.Queue(
            self,
            "IngestDeadLetters",
            encryption=sqs.QueueEncryption.SQS_MANAGED,
            enforce_ssl=True,
            retention_period=Duration.days(14),
        )
        queue = sqs.Queue(
            self,
            "IngestQueue",
            encryption=sqs.QueueEncryption.SQS_MANAGED,
            enforce_ssl=True,
            # A message that SQS itself dead-letters keeps its age, so keep this shorter.
            retention_period=Duration.days(4),
            visibility_timeout=Duration.seconds(30),
            # A backstop: the worker dead-letters with a reason after 5 deliveries.
            dead_letter_queue=sqs.DeadLetterQueue(queue=dead_letters, max_receive_count=8),
        )
        cloudwatch.Alarm(
            self,
            "DeadLetterAlarm",
            alarm_description="A document could not be indexed. No notification target is set.",
            metric=dead_letters.metric_approximate_number_of_messages_visible(statistic="Maximum"),
            threshold=1,
            evaluation_periods=1,
            comparison_operator=cloudwatch.ComparisonOperator.GREATER_THAN_OR_EQUAL_TO_THRESHOLD,
            treat_missing_data=cloudwatch.TreatMissingData.NOT_BREACHING,
        )

        def random_secret(name: str, description: str) -> secrets.Secret:
            return secrets.Secret(
                self,
                name,
                description=description,
                generate_secret_string=secrets.SecretStringGenerator(
                    password_length=48, exclude_punctuation=True
                ),
            )

        openfga_token = random_secret("OpenFgaToken", "Pre-shared key of OpenFGA.")
        qdrant_key = random_secret("QdrantApiKey", "API key of Qdrant.")
        openai_key = random_secret(
            "OpenAiApiKey", "Replace the generated value with a real OpenAI API key."
        )

        # --- Compute ---
        cluster = ecs.Cluster(self, "Cluster", vpc=vpc)
        namespace = cluster.add_default_cloud_map_namespace(name=NAMESPACE)

        def log_driver(name: str) -> ecs.LogDriver:
            return ecs.LogDrivers.aws_logs(
                stream_prefix=name,
                log_group=logs.LogGroup(
                    self,
                    f"{name}Logs",
                    retention=logs.RetentionDays.ONE_MONTH,
                    removal_policy=RemovalPolicy.DESTROY,
                ),
            )

        def fargate_task(name: str, cpu: int, memory: int) -> ecs.FargateTaskDefinition:
            return ecs.FargateTaskDefinition(
                self,
                f"{name}Task",
                cpu=cpu,
                memory_limit_mib=memory,
                runtime_platform=ecs.RuntimePlatform(
                    cpu_architecture=ecs.CpuArchitecture.ARM64,
                    operating_system_family=ecs.OperatingSystemFamily.LINUX,
                ),
            )

        def service(
            name: str,
            task: ecs.FargateTaskDefinition,
            sg: ec2.SecurityGroup,
            desired: int,
            *,
            discover_as: str | None = None,
            grace: Duration | None = None,
        ) -> ecs.FargateService:
            return ecs.FargateService(
                self,
                f"{name}Service",
                cluster=cluster,
                task_definition=task,
                security_groups=[sg],
                vpc_subnets=ec2.SubnetSelection(subnet_type=ec2.SubnetType.PRIVATE_WITH_EGRESS),
                assign_public_ip=False,
                desired_count=desired,
                min_healthy_percent=100,
                max_healthy_percent=200,
                circuit_breaker=ecs.DeploymentCircuitBreaker(rollback=True),
                health_check_grace_period=grace,
                cloud_map_options=ecs.CloudMapOptions(name=discover_as) if discover_as else None,
            )

        # OpenFGA
        openfga_task = fargate_task("OpenFga", 512, 1024)
        datastore = {
            "OPENFGA_DATASTORE_ENGINE": "postgres",
            "OPENFGA_DATASTORE_URI": (
                f"postgres://{database.db_instance_endpoint_address}:{POSTGRES_PORT}"
                "/openfga?sslmode=require"
            ),
        }
        datastore_secrets = {
            "OPENFGA_DATASTORE_USERNAME": ecs.Secret.from_secrets_manager(
                database.secret, "username"
            ),
            "OPENFGA_DATASTORE_PASSWORD": ecs.Secret.from_secrets_manager(
                database.secret, "password"
            ),
        }
        migrate = openfga_task.add_container(
            "migrate",
            image=ecs.ContainerImage.from_registry(OPENFGA_IMAGE),
            command=["migrate"],
            essential=False,
            environment=datastore,
            secrets=datastore_secrets,
            logging=log_driver("OpenFgaMigrate"),
        )
        openfga = openfga_task.add_container(
            "openfga",
            image=ecs.ContainerImage.from_registry(OPENFGA_IMAGE),
            command=["run"],
            environment=datastore
            | {
                "OPENFGA_AUTHN_METHOD": "preshared",
                "OPENFGA_PLAYGROUND_ENABLED": "false",
                "OPENFGA_LOG_FORMAT": "json",
                # ADR-015: with the defaults a burst on cold data misses the check deadline.
                "OPENFGA_DATASTORE_MAX_OPEN_CONNS": "80",
                "OPENFGA_DATASTORE_MAX_IDLE_CONNS": "80",
                "OPENFGA_MAX_CONCURRENT_CHECKS_PER_BATCH_CHECK": "10",
            },
            secrets=datastore_secrets
            | {"OPENFGA_AUTHN_PRESHARED_KEYS": ecs.Secret.from_secrets_manager(openfga_token)},
            port_mappings=[ecs.PortMapping(container_port=OPENFGA_PORT)],
            health_check=ecs.HealthCheck(
                command=["CMD", "/usr/local/bin/grpc_health_probe", "-addr=localhost:8081"]
            ),
            logging=log_driver("OpenFga"),
        )
        openfga.add_container_dependencies(
            ecs.ContainerDependency(
                container=migrate, condition=ecs.ContainerDependencyCondition.SUCCESS
            )
        )
        openfga_service = service("OpenFga", openfga_task, openfga_sg, 1, discover_as="openfga")
        openfga_service.node.add_dependency(database)

        # Qdrant: it needs a block device (no NFS, so no EFS) that outlives its task, which
        # Fargate cannot give. It runs as an ECS service on one EC2 host with its own volume.
        qdrant_service = self._qdrant(
            vpc,
            cluster,
            namespace,
            qdrant_sg,
            host_sg,
            qdrant_key,
            qdrant_ami,
            log_driver("Qdrant"),
        )

        # Application
        def image(target: str) -> ecs.ContainerImage:
            return ecs.ContainerImage.from_asset(
                str(ROOT),
                target=target,
                platform=ecr_assets.Platform.LINUX_ARM64,
                ignore_mode=IgnoreMode.DOCKER,
            )

        common = {
            "KB_DSN": (
                f"postgresql://kb@{database.db_instance_endpoint_address}:{POSTGRES_PORT}"
                "/kb?sslmode=require"
            ),
            "KB_OPENFGA_URL": f"http://openfga.{NAMESPACE}:{OPENFGA_PORT}",
            "KB_COLLECTION": COLLECTION,
            "AWS_REGION": self.region,
            "AWS_DEFAULT_REGION": self.region,  # the name boto3 reads
        }
        if openfga_store_id and openfga_model_id:
            common |= {
                "KB_OPENFGA_STORE_ID": openfga_store_id,
                "KB_OPENFGA_MODEL_ID": openfga_model_id,
            }
        search = common | {"QDRANT_URL": f"http://qdrant.{NAMESPACE}:{QDRANT_PORT}"}
        tokens = {
            "RBAC_JWT_JWKS_URL": jwks,
            "RBAC_JWT_ISSUER": issuer,
            "RBAC_MCP_RESOURCE_URL": mcp_url,
        }
        queue_env = {
            "KB_QUEUE_BACKEND": "sqs",
            "KB_SQS_QUEUE_URL": queue.queue_url,
            "KB_SQS_DLQ_URL": dead_letters.queue_url,
            "KB_S3_BUCKET": bodies.bucket_name,
        }
        # psycopg reads PGPASSWORD, so the password is in no connection string.
        base_secrets = {
            "PGPASSWORD": ecs.Secret.from_secrets_manager(database.secret, "password"),
            "KB_OPENFGA_TOKEN": ecs.Secret.from_secrets_manager(openfga_token),
        }
        search_secrets = base_secrets | {
            "KB_QDRANT_API_KEY": ecs.Secret.from_secrets_manager(qdrant_key)
        }
        answer_secrets = search_secrets | {
            "OPENAI_API_KEY": ecs.Secret.from_secrets_manager(openai_key)
        }

        api_task = fargate_task("Api", 2048, 4096)
        api_task.add_container(
            "api",
            image=image("api"),
            environment=search | tokens | queue_env | {"RBAC_HOST": "0.0.0.0"},  # noqa: S104
            secrets=answer_secrets,
            port_mappings=[ecs.PortMapping(container_port=API_PORT)],
            logging=log_driver("Api"),
        )
        mcp_task = fargate_task("Mcp", 2048, 4096)
        mcp_task.add_container(
            "mcp",
            image=image("mcp"),
            # Read-only: it never queues anything, so it gets no queue.
            environment=search | tokens | {"RBAC_MCP_HOST": "0.0.0.0"},  # noqa: S104
            secrets=answer_secrets,
            port_mappings=[ecs.PortMapping(container_port=MCP_PORT)],
            logging=log_driver("Mcp"),
        )
        ingest_task = fargate_task("Ingest", 1024, 4096)
        ingest_task.add_container(
            "ingest",
            image=image("worker"),
            command=["python", "-m", "rbac_ingest", "worker"],
            environment=search | queue_env,
            secrets=search_secrets,
            stop_timeout=Duration.seconds(120),
            logging=log_driver("Ingest"),
        )
        acl_task = fargate_task("Acl", 256, 512)
        acl_task.add_container(
            "acl",
            image=image("worker"),
            command=["python", "-m", "rbac_acl.worker"],
            environment=common,
            secrets=base_secrets,
            logging=log_driver("Acl"),
        )

        # Exactly the calls the code makes (rbac_ingest/sqs.py).
        def allow_actions(
            task: ecs.FargateTaskDefinition, actions: list[str], resource: str
        ) -> None:
            task.add_to_task_role_policy(iam.PolicyStatement(actions=actions, resources=[resource]))

        claims = bodies.arn_for_objects("ingest/*")
        allow_actions(api_task, ["s3:PutObject"], claims)
        allow_actions(api_task, ["sqs:SendMessage", "sqs:GetQueueAttributes"], queue.queue_arn)
        allow_actions(ingest_task, ["s3:GetObject"], claims)
        # Without it S3 answers "access denied" for a missing body instead of "no such key".
        allow_actions(ingest_task, ["s3:ListBucket"], bodies.bucket_arn)
        allow_actions(
            ingest_task,
            ["sqs:ReceiveMessage", "sqs:DeleteMessage", "sqs:ChangeMessageVisibility"],
            queue.queue_arn,
        )
        allow_actions(ingest_task, ["sqs:SendMessage"], dead_letters.queue_arn)

        api = service("Api", api_task, api_sg, count, grace=Duration.minutes(5))
        mcp = service("Mcp", mcp_task, mcp_sg, count, grace=Duration.minutes(5))
        ingest = service("Ingest", ingest_task, ingest_sg, count)
        acl = service("Acl", acl_task, acl_sg, count)
        for dependent in (api, mcp, ingest, acl):
            dependent.node.add_dependency(openfga_service)
            dependent.node.add_dependency(qdrant_service)

        balancer = self._load_balancer(vpc, alb_sg, certificate, api, mcp)

        # What the one-off tasks in README.md need.
        private = vpc.select_subnets(subnet_type=ec2.SubnetType.PRIVATE_WITH_EGRESS)
        for name, value in {
            "LoadBalancerDns": balancer.load_balancer_dns_name,
            "ClusterName": cluster.cluster_name,
            "ApiTaskDefinitionArn": api_task.task_definition_arn,
            "ApiSecurityGroupId": api_sg.security_group_id,
            "IngestTaskDefinitionArn": ingest_task.task_definition_arn,
            "IngestSecurityGroupId": ingest_sg.security_group_id,
            "PrivateSubnetId": private.subnet_ids[0],
            "OpenAiSecretArn": openai_key.secret_arn,
        }.items():
            CfnOutput(self, name, value=value)

    def _parameter(self, name: str, description: str) -> str:
        return CfnParameter(
            self, name, type="String", min_length=1, description=description
        ).value_as_string

    def _qdrant(
        self,
        vpc: ec2.Vpc,
        cluster: ecs.Cluster,
        namespace: discovery.INamespace,
        task_sg: ec2.SecurityGroup,
        host_sg: ec2.SecurityGroup,
        api_key: secrets.Secret,
        ami: CfnParameter,
        logging: ecs.LogDriver,
    ) -> ecs.Ec2Service:
        subnet = vpc.private_subnets[0]
        volume = ec2.Volume(
            self,
            "QdrantData",
            availability_zone=subnet.availability_zone,
            size=Size.gibibytes(50),
            volume_type=ec2.EbsDeviceVolumeType.GP3,
            encrypted=True,
            removal_policy=RemovalPolicy.RETAIN,
        )
        role = iam.Role(
            self,
            "QdrantHostRole",
            assumed_by=iam.ServicePrincipal("ec2.amazonaws.com"),
            managed_policies=[
                iam.ManagedPolicy.from_aws_managed_policy_name(
                    "service-role/AmazonEC2ContainerServiceforEC2Role"
                )
            ],
        )
        user_data = ec2.UserData.for_linux()
        # Fails closed: the host joins the cluster, marked ready, only with the volume mounted,
        # and the directory under the mount point refuses writes.
        user_data.add_commands(
            "set -euo pipefail",
            f"volume={volume.volume_id}",
            "device=/dev/disk/by-id/nvme-Amazon_Elastic_Block_Store_${volume/-/}",
            'for _ in $(seq 120); do [ -e "$device" ] && break; sleep 5; done',
            'test -e "$device"',
            # Format only a volume that is positively blank (blkid exits 2).
            'found=0; blkid -p "$device" || found=$?',
            'if [ "$found" = 2 ]; then mkfs.xfs "$device"; else test "$found" = 0; fi',
            f"mkdir -p {DATA_PATH} && chattr +i {DATA_PATH}",
            f'echo "$device {DATA_PATH} xfs defaults,nofail 0 2" >> /etc/fstab',
            f"mount {DATA_PATH}",
            "cat >> /etc/ecs/ecs.config <<CONFIG",
            f"ECS_CLUSTER={cluster.cluster_name}",
            'ECS_INSTANCE_ATTRIBUTES={"qdrant-data":"ready"}',
            "ECS_AWSVPC_BLOCK_IMDS=true",
            "CONFIG",
        )
        host = ec2.Instance(
            self,
            "QdrantHost",
            vpc=vpc,
            vpc_subnets=ec2.SubnetSelection(subnets=[subnet]),
            instance_type=ec2.InstanceType("t4g.medium"),
            machine_image=PinnedImage(ami.value_as_string),
            security_group=host_sg,
            role=role,
            user_data=user_data,
            require_imdsv2=True,
            associate_public_ip_address=False,
            block_devices=[
                ec2.BlockDevice(
                    device_name="/dev/xvda",
                    volume=ec2.BlockDeviceVolume.ebs(
                        30, encrypted=True, volume_type=ec2.EbsDeviceVolumeType.GP3
                    ),
                )
            ],
        )
        ec2.CfnVolumeAttachment(
            self,
            "QdrantDataAttachment",
            device="/dev/sdf",
            instance_id=host.instance_id,
            volume_id=volume.volume_id,
        )

        task = ecs.Ec2TaskDefinition(self, "QdrantTask", network_mode=ecs.NetworkMode.AWS_VPC)
        task.add_volume(name="data", host=ecs.Host(source_path=DATA_PATH))
        container = task.add_container(
            "qdrant",
            image=ecs.ContainerImage.from_registry(QDRANT_IMAGE),
            environment={"QDRANT__TELEMETRY_DISABLED": "true"},
            secrets={"QDRANT__SERVICE__API_KEY": ecs.Secret.from_secrets_manager(api_key)},
            memory_reservation_mib=3072,
            port_mappings=[ecs.PortMapping(container_port=QDRANT_PORT)],
            logging=logging,
        )
        container.add_mount_points(
            ecs.MountPoint(container_path="/qdrant/storage", source_volume="data", read_only=False)
        )
        # The host registers itself, which CDK cannot see, so say that the cluster has one.
        hosted = ecs.Cluster.from_cluster_attributes(
            self,
            "QdrantCluster",
            cluster_name=cluster.cluster_name,
            vpc=vpc,
            security_groups=[],
            has_ec2_capacity=True,
        )
        service = ecs.Ec2Service(
            self,
            "QdrantService",
            cluster=hosted,
            task_definition=task,
            security_groups=[task_sg],
            vpc_subnets=ec2.SubnetSelection(subnets=[subnet]),
            desired_count=1,
            # One volume, one writer: the old task stops before the new one starts.
            min_healthy_percent=0,
            max_healthy_percent=100,
            circuit_breaker=ecs.DeploymentCircuitBreaker(rollback=True),
            cloud_map_options=ecs.CloudMapOptions(name="qdrant", cloud_map_namespace=namespace),
            placement_constraints=[
                ecs.PlacementConstraint.member_of("attribute:qdrant-data == ready")
            ],
        )

        # The index is the only copy of what was uploaded, once the queued bodies expire.
        plan = backup.BackupPlan(self, "QdrantBackup")
        plan.add_rule(
            backup.BackupPlanRule(
                rule_name="daily",
                schedule_expression=events.Schedule.cron(hour="3", minute="0"),
                delete_after=Duration.days(7),
            )
        )
        arn = self.format_arn(service="ec2", resource="volume", resource_name=volume.volume_id)
        plan.add_selection("Volume", resources=[backup.BackupResource.from_arn(arn)])
        return service

    def _load_balancer(
        self,
        vpc: ec2.Vpc,
        security_group: ec2.SecurityGroup,
        certificate_arn: str,
        api: ecs.FargateService,
        mcp: ecs.FargateService,
    ) -> elb.ApplicationLoadBalancer:
        balancer = elb.ApplicationLoadBalancer(
            self,
            "Alb",
            vpc=vpc,
            internet_facing=True,
            security_group=security_group,
            drop_invalid_header_fields=True,
            deletion_protection=True,
            idle_timeout=Duration.seconds(120),  # a query may take 90
        )
        balancer.add_redirect()  # port 80 to 443
        listener = balancer.add_listener(
            "Https",
            port=HTTPS,
            certificates=[elb.ListenerCertificate.from_arn(certificate_arn)],
            ssl_policy=elb.SslPolicy.RECOMMENDED_TLS,
            # Only the paths named below get through. Blocking /readyz instead would not do:
            # the balancer matches the path as sent, and the application decodes "%72eadyz".
            default_action=elb.ListenerAction.fixed_response(404),
        )
        listener.add_targets(
            "ApiTargets",
            port=API_PORT,
            protocol=elb.ApplicationProtocol.HTTP,
            targets=[api],
            priority=10,
            conditions=[elb.ListenerCondition.path_patterns(list(API_PATHS))],
            # Liveness only: failing on a dependency outage would make ECS replace tasks.
            health_check=elb.HealthCheck(path="/healthz"),
        )
        listener.add_targets(
            "McpTargets",
            port=MCP_PORT,
            protocol=elb.ApplicationProtocol.HTTP,
            targets=[mcp],
            priority=20,
            conditions=[
                elb.ListenerCondition.path_patterns(
                    ["/mcp", "/mcp/*", "/.well-known/oauth-protected-resource*"]
                )
            ],
            health_check=elb.HealthCheck(path="/.well-known/oauth-protected-resource/mcp"),
        )
        return balancer
