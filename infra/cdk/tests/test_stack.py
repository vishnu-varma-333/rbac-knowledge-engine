"""Assertions on the synthesized template. They need no AWS account and open no connection.

They show what CloudFormation would be asked for, not that AWS accepts it.
"""

import json
from fnmatch import fnmatchcase
from functools import cache
from typing import Any

import aws_cdk as cdk
import pytest
from aws_cdk.assertions import Template
from fastapi.routing import APIRoute
from kb_stack import KnowledgeStack
from rbac_api.app import create_app
from rbac_api.config import Settings
from rbac_api.fakes import FakeWorld

IDS = {"openfga_store_id": "01STORE", "openfga_model_id": "01MODEL"}
Resources = dict[str, dict[str, Any]]


@cache
def template(ready: bool = True) -> dict[str, Any]:
    app = cdk.App()
    stack = KnowledgeStack(app, "Test", **(IDS if ready else {}))
    return dict(Template.from_stack(stack).to_json())


def of_type(kind: str, ready: bool = True) -> Resources:
    return {k: v for k, v in template(ready)["Resources"].items() if v["Type"] == kind}


def properties(kind: str) -> list[dict[str, Any]]:
    return [r["Properties"] for r in of_type(kind).values()]


def only(kind: str) -> dict[str, Any]:
    (found,) = properties(kind)
    return found


def group_name(reference: Any) -> str:
    """ "ApiSg" from {"Fn::GetAtt": ["ApiSg1A2B3C4D", "GroupId"]}."""
    logical_id = reference["Fn::GetAtt"][0]
    return str(of_type("AWS::EC2::SecurityGroup")[logical_id]["Properties"]["GroupDescription"])


def rules(direction: str) -> list[tuple[str, dict[str, Any]]]:
    """(owning group, rule) for inline and standalone rules alike."""
    found = [
        (str(g["GroupDescription"]), rule)
        for g in properties("AWS::EC2::SecurityGroup")
        for rule in g.get(f"SecurityGroup{direction}", [])
    ]
    found += [
        (group_name(r["GroupId"]), r) for r in properties(f"AWS::EC2::SecurityGroup{direction}")
    ]
    return found


# --- Network exposure ---


def test_only_the_load_balancer_accepts_the_internet() -> None:
    open_to_all = {
        (owner, rule["FromPort"], rule["ToPort"])
        for owner, rule in rules("Ingress")
        if "CidrIp" in rule or "CidrIpv6" in rule
    }
    assert open_to_all == {("Load balancer", 80, 80), ("Load balancer", 443, 443)}


def test_who_may_reach_whom() -> None:
    reaches = {
        (group_name(rule["SourceSecurityGroupId"]), owner, rule["FromPort"])
        for owner, rule in rules("Ingress")
        if "SourceSecurityGroupId" in rule
    }
    api, mcp, ingest, acl = "API tasks", "MCP tasks", "Ingest worker tasks", "ACL worker tasks"
    fga, db, qdrant = "OpenFGA tasks", "PostgreSQL", "Qdrant task interface"
    assert reaches == {
        ("Load balancer", api, 8000),
        ("Load balancer", mcp, 8001),
        *((caller, fga, 8080) for caller in (api, mcp, ingest, acl)),
        *((caller, qdrant, 6333) for caller in (api, mcp, ingest)),
        *((caller, db, 5432) for caller in (api, mcp, ingest, acl, fga)),
    }


def test_the_only_way_out_to_the_internet_is_https() -> None:
    for owner, rule in rules("Egress"):
        if "CidrIp" in rule and rule["CidrIp"] != "255.255.255.255/32":  # CDK's "no egress"
            assert (rule["FromPort"], rule["ToPort"]) == (443, 443), owner
            assert owner not in ("PostgreSQL", "Qdrant task interface")


def test_nothing_but_the_load_balancer_has_a_public_address() -> None:
    database = only("AWS::RDS::DBInstance")
    assert database["PubliclyAccessible"] is False
    for service in properties("AWS::ECS::Service"):
        network = service["NetworkConfiguration"]["AwsvpcConfiguration"]
        assert network["AssignPublicIp"] == "DISABLED"
    host = only("AWS::EC2::Instance")
    assert host["NetworkInterfaces"][0]["AssociatePublicIpAddress"] is False
    assert only("AWS::ElasticLoadBalancingV2::LoadBalancer")["Scheme"] == "internet-facing"


def test_tls_at_the_edge() -> None:
    listeners = {p["Port"]: p for p in properties("AWS::ElasticLoadBalancingV2::Listener")}
    assert set(listeners) == {80, 443}
    assert listeners[443]["Protocol"] == "HTTPS" and listeners[443]["Certificates"]
    assert "TLS13" in listeners[443]["SslPolicy"]
    (redirect,) = listeners[80]["DefaultActions"]
    assert redirect["Type"] == "redirect" and redirect["RedirectConfig"]["Protocol"] == "HTTPS"


# --- Data at rest and in transit ---


def test_everything_that_holds_data_is_encrypted() -> None:
    database = only("AWS::RDS::DBInstance")
    assert database["StorageEncrypted"] is True and database["DeletionProtection"] is True
    assert database["Engine"] == "postgres" and str(database["EngineVersion"]).startswith("16")
    volume = only("AWS::EC2::Volume")
    assert volume["Encrypted"] is True
    (held,) = of_type("AWS::EC2::Volume").values()
    assert held["DeletionPolicy"] == "Retain"
    for queue in properties("AWS::SQS::Queue"):
        assert queue["SqsManagedSseEnabled"] is True
    bucket = only("AWS::S3::Bucket")
    assert bucket["BucketEncryption"]
    assert all(bucket["PublicAccessBlockConfiguration"].values())
    assert len(bucket["PublicAccessBlockConfiguration"]) == 4
    (template_,) = [p for p in properties("AWS::EC2::LaunchTemplate")]
    assert template_["LaunchTemplateData"]["MetadataOptions"]["HttpTokens"] == "required"
    for device in only("AWS::EC2::Instance")["BlockDeviceMappings"]:
        assert device["Ebs"]["Encrypted"] is True


def test_queues_and_bucket_refuse_plain_http() -> None:
    policies = properties("AWS::SQS::QueuePolicy") + properties("AWS::S3::BucketPolicy")
    assert len(policies) == 3
    for policy in policies:
        assert any(
            s["Effect"] == "Deny" and s["Condition"] == {"Bool": {"aws:SecureTransport": "false"}}
            for s in policy["PolicyDocument"]["Statement"]
        )


def test_queue_retention_and_redrive() -> None:
    queues = sorted(properties("AWS::SQS::Queue"), key=lambda q: "RedrivePolicy" in q)
    dead, main = queues
    assert main["RedrivePolicy"]["maxReceiveCount"] == 8  # above the worker's 5 attempts
    assert main["MessageRetentionPeriod"] < dead["MessageRetentionPeriod"]
    (rule,) = only("AWS::S3::Bucket")["LifecycleConfiguration"]["Rules"]
    # The worker dead-letters by sending a new message, so the two retentions add up.
    longest = main["MessageRetentionPeriod"] + dead["MessageRetentionPeriod"]
    assert rule["ExpirationInDays"] * 86400 > longest


# --- IAM ---


def role_statements() -> dict[str, list[dict[str, Any]]]:
    """Logical id of a role -> the statements of its inline policies."""
    found: dict[str, list[dict[str, Any]]] = {}
    for policy in properties("AWS::IAM::Policy"):
        for role in policy["Roles"]:
            found.setdefault(role["Ref"], []).extend(policy["PolicyDocument"]["Statement"])
    return found


def as_list(value: Any) -> list[Any]:
    return value if isinstance(value, list) else [value]


def task_permissions(container: str) -> set[str]:
    for definition in properties("AWS::ECS::TaskDefinition"):
        if container in [c["Name"] for c in definition["ContainerDefinitions"]]:
            role = definition["TaskRoleArn"]["Fn::GetAtt"][0]
            return {
                action for s in role_statements().get(role, []) for action in as_list(s["Action"])
            }
    raise AssertionError(container)


def test_each_task_may_do_what_its_code_does_and_no_more() -> None:
    assert task_permissions("api") == {
        "s3:PutObject",
        "sqs:SendMessage",
        "sqs:GetQueueAttributes",
    }
    assert task_permissions("ingest") == {
        "s3:GetObject",
        "s3:ListBucket",
        "sqs:ReceiveMessage",
        "sqs:DeleteMessage",
        "sqs:ChangeMessageVisibility",
        "sqs:SendMessage",
    }
    for container in ("mcp", "acl", "openfga", "qdrant"):
        assert task_permissions(container) == set(), container


def test_no_wildcard_actions_and_no_unexplained_wildcard_resources() -> None:
    for statements in role_statements().values():
        for s in statements:
            if s["Effect"] != "Allow":
                continue
            actions = as_list(s["Action"])
            assert not any("*" in action for action in actions), actions
            if "*" in as_list(s["Resource"]):
                # ECR has no per-repository form of this call.
                assert actions == ["ecr:GetAuthorizationToken"]


def test_no_secret_is_written_into_a_task_definition() -> None:
    injected: set[str] = set()
    for definition in properties("AWS::ECS::TaskDefinition"):
        for container in definition["ContainerDefinitions"]:
            plain = {e["Name"]: json.dumps(e["Value"]) for e in container.get("Environment", [])}
            for name, value in plain.items():
                assert not any(w in name for w in ("PASSWORD", "SECRET", "API_KEY")), name
                assert not name.endswith("TOKEN") and "resolve:secretsmanager" not in value
            injected |= {s["Name"] for s in container.get("Secrets", [])}
    assert {"PGPASSWORD", "KB_OPENFGA_TOKEN", "OPENAI_API_KEY"} <= injected


# --- Configuration ---


def environment(container: str, ready: bool = True) -> dict[str, str]:
    """As the process would see it, with placeholders for what only AWS knows."""
    for definition in of_type("AWS::ECS::TaskDefinition", ready).values():
        for found in definition["Properties"]["ContainerDefinitions"]:
            if found["Name"] == container:
                plain = {
                    e["Name"]: e["Value"] if isinstance(e["Value"], str) else "placeholder"
                    for e in found.get("Environment", [])
                }
                return plain | {s["Name"]: "injected" for s in found.get("Secrets", [])}
    raise AssertionError(container)


@pytest.mark.parametrize(("container", "backend"), [("api", "sqs"), ("mcp", "redis")])
def test_the_application_accepts_its_environment(container: str, backend: str) -> None:
    env = environment(container)
    env["RBAC_JWT_JWKS_URL"] = "https://id.example.com/keys"
    settings = Settings.from_env(env)
    assert settings.queue_backend == backend  # MCP never queues anything
    assert settings.jwt_secret is None and not settings.dev_test_principal
    assert settings.qdrant_api_key is not None
    # Neither a fake model nor the development trace may be switched on.
    assert "RBAC_ANSWER_MODEL" not in env and "RBAC_DEV_TRACE" not in env
    assert settings.answer_model == "openai" and not settings.dev_trace


def test_the_balancer_forwards_only_named_paths() -> None:
    listeners = {p["Port"]: p for p in properties("AWS::ElasticLoadBalancingV2::Listener")}
    (default,) = listeners[443]["DefaultActions"]
    assert default["Type"] == "fixed-response"
    assert default["FixedResponseConfig"]["StatusCode"] == "404"
    patterns: list[str] = []
    for rule in properties("AWS::ElasticLoadBalancingV2::ListenerRule"):
        for condition in rule["Conditions"]:
            patterns += condition["PathPatternConfig"]["Values"]

    def forwarded(path: str) -> bool:
        return any(fnmatchcase(path, pattern) for pattern in patterns)

    for hidden in ("/readyz", "/%72eadyz", "/readyz/", "//readyz", "/READYZ", "/healthz"):
        assert not forwarded(hidden), hidden
    # A new endpoint has to be added to the stack, or left out on purpose here.
    settings = Settings.from_env({"RBAC_JWT_SECRET": "x" * 32})
    app = create_app(FakeWorld().services(), settings)
    routes = {r.path for r in app.routes if isinstance(r, APIRoute)}
    for path in routes - {"/healthz", "/readyz"}:
        assert forwarded(path.replace("{doc_id}", "rfc-1")), path


def test_the_worker_reads_the_same_queue() -> None:
    api, ingest = environment("api"), environment("ingest")
    for name in ("KB_QUEUE_BACKEND", "KB_COLLECTION", "KB_SQS_QUEUE_URL", "KB_S3_BUCKET"):
        assert api[name] == ingest[name]
    assert ingest["KB_QUEUE_BACKEND"] == "sqs"


def test_application_services_wait_for_the_openfga_ids() -> None:
    def counts(ready: bool) -> list[int]:
        return sorted(
            r["Properties"]["DesiredCount"] for r in of_type("AWS::ECS::Service", ready).values()
        )

    assert counts(False) == [0, 0, 0, 0, 1, 1]  # OpenFGA and Qdrant run
    assert counts(True) == [1] * 6
    assert "KB_OPENFGA_STORE_ID" not in environment("api", ready=False)


def test_third_party_images_are_pinned_by_digest() -> None:
    images = [
        c["Image"]
        for d in properties("AWS::ECS::TaskDefinition")
        for c in d["ContainerDefinitions"]
        if isinstance(c["Image"], str)
    ]
    assert len(images) == 3 and all("@sha256:" in image for image in images)
