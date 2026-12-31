"""`cdk synth` entry point. No account or region is fixed, so nothing is looked up in AWS."""

import aws_cdk as cdk
from kb_stack import KnowledgeStack

app = cdk.App()
KnowledgeStack(
    app,
    "RbacKnowledge",
    openfga_store_id=app.node.try_get_context("openfga_store_id"),
    openfga_model_id=app.node.try_get_context("openfga_model_id"),
)
app.synth()
