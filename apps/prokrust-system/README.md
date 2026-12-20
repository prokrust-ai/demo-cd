# prokrust-system

Requires `prokrust-crd`, cert-manager, Argo Workflows, Kubernetes 1.35–1.37 and ARM64 nodes.
The Argo CD Application uses the externally managed `prokrust` AppProject and manual sync.

`values.yaml` contains the demo cluster's IPv6 network rules, AWS IRSA role and
Argo Workflows controller identity. Artifact access uses IRSA; registry and licensing
use the existing `harbor-reader` and `prokrust-license-credential` Secrets.
Adapt these settings when using another cluster.

The System and CRD Applications enable the same twelve providers through
`features.connectors`. Their chart versions come from the [core release](../../README.md).
System mounts each registration in the application controller and Web API.
It verifies both the bundled connector images and the core runtime images
using the signed evidence delivered in the System chart.

`connectors/common.yaml` configures shared scheduling and network settings.
The `bigquery`, `github` and `s3` overrides preserve the existing workspace
identities, token audiences and egress rules. GitHub remains scoped to UCI.
ADLS, Databricks, PostgreSQL, Redshift and Snowflake register for discovery
without workspace bindings, credentials, source endpoints or connections.
Connecting a real account requires explicit workspace access and provider
configuration in a separate change.

The license deactivation Job runs before a cascading deletion of this System
Application. Ordinary syncs, individual resource pruning and orphaning the
Application preserve the activation.

HTTPRoutes, TLS, ExternalSecrets and environment-specific NetworkPolicies are managed
in the private deployment repository. Browser access uses `https://demo.prokrust.ai`
and OIDC/session Secrets `prokrust-demo-ory` and `prokrust-browser-sessions`.
Workflow links use the existing `/argo` endpoint.
Register `https://demo.prokrust.ai/auth/callback/sso` as the OIDC client's redirect URI.

See the [chart configuration](https://github.com/prokrust-ai/helm-charts/tree/main/charts/prokrust-system).

The S3 connector grants the UCI workspace access through `connectors/s3.yaml`. Its runtime uses separate identities for source reads and artifact staging.
