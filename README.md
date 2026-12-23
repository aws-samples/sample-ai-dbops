# AWS AI DBOps Samples — unified DB operations console

**English** | [한국어](README_ko.md)

> ## ⚠️ Non-Production Sample Code — NOT FOR PRODUCTION USE
>
> This is **sample code**, provided for **non-production, educational/demonstration
> purposes only**. It is not intended for production use without further review,
> hardening, and testing. You are responsible for reviewing, securing, and adapting
> this code before any production use. Provided under the **MIT-0** license with no
> warranty. Always run cleanup after testing to avoid ongoing AWS charges.

Sample code that installs monitoring on AWS databases you already run, and lets you use AI incident investigation and central management from one screen.
**This repository does not create sample databases or sample infrastructure.** The monitoring targets are the databases you already have.

![First screen of the unified console](unified-console/workshop/assets/en/01-home-1.png)

## Getting started

If this is your first time, the fastest way is to follow the [workshop guide](https://d31cbprld1nms3.cloudfront.net/en/index.html) from the beginning. Its nine chapters take you from creating the console stack through installing monitoring, AI investigation and central management to cleanup, with pictures of the real screens (a Korean edition is included; the waiting time alone is about 2.5 hours).

| Situation | Document to follow |
|---|---|
| Follow along from start to finish while looking at the screens | [Workshop guide](https://d31cbprld1nms3.cloudfront.net/en/index.html) (source: [`unified-console/workshop/`](unified-console/workshop/README.md) (Korean)) |
| Start with the console in an AWS account you have not used before | [Install the unified console with one CloudFormation stack](unified-console/host/QUICK_CREATE_en.md) |
| The monitoring infrastructure and the AI stack already exist | [Deploy the unified console on existing infrastructure](unified-console/host/DEPLOYMENT_en.md) |
| Open the three functions together on your own PC | [Running the unified console](unified-console/README_en.md) |
| Use only the installer (web console or CLI) | [Installer guide](installer/README_en.md), [Installer console quick start](installer/console/QUICK_START_en.md) |

## Architecture

One console stack creates the sign-in (Cognito), the HTTPS address (CloudFront) and the console host (EC2). Monitoring and the AI stack are deployed afterwards from the console screens.

```mermaid
flowchart LR
  user([Operator's browser])

  subgraph console["Console stack (one CloudFormation stack)"]
    cf["CloudFront<br/>checks the allowed IP addresses"]
    cognito["Cognito<br/>sign-in · permission groups"]
    origin["API Gateway → NLB"]
    subgraph host["Console host (EC2, private subnet) — unified-console/run.py"]
      ai["AI console server<br/>checks sign-in · serves the screens · forwards requests"]
      inst["Install · deploy module<br/>installer/console"]
      central["Central management module<br/>central-console"]
      trigger["Threshold trigger<br/>ai-agent/trigger"]
    end
  end

  subgraph monitoring["Created by Install · deploy"]
    eks["EKS<br/>Prometheus · exporters · Grafana · alerts"]
    amp[("Amazon Managed Service<br/>for Prometheus<br/>metric mirror for AI")]
  end

  subgraph aistack["Created by AI stack deployment"]
    workflow["Investigation workflow<br/>Step Functions"]
    harness["AgentCore Harness · Gateway<br/>diagnosis tools"]
    executor["Action executor<br/>approved actions only"]
  end

  db[("Existing DBs<br/>Aurora · RDS · ElastiCache")]

  user --> cf --> origin --> ai
  user -. sign-in .-> cognito
  ai --> inst
  ai --> central
  inst -- "deploy.sh" --> eks
  central -- "Apply to operations" --> eks
  eks -- "collects metrics" --> db
  eks -- "remote write" --> amp
  ai -- "investigation request · action approval" --> workflow
  trigger -- "threshold exceeded" --> workflow
  workflow --> harness
  workflow --> executor
  harness -- "diagnosis" --> db
  harness -. "metric queries" .-> amp
  executor -- "action" --> db
```

- The AI console server receives the browser's requests, checks the sign-in and the permissions, and forwards Install · deploy and Central management requests to the two modules on the same host (local ports). `unified-console/run.py` is the entry point that starts the three modules together.
- The console host is in a private subnet and has no public IP address. You reach it only through the CloudFront address, and only from the addresses listed in the stack's `AllowedCidrs`.

## The three functions of the console

| Menu | Code | What it does |
|---|---|---|
| Install · deploy | `installer/` | The base deployment wizard lets you choose existing DBs and deploys EKS · Prometheus · exporters · Grafana · alerts (`installer/deploy.sh`). Creating monitoring accounts, the seven add-ons (Custom metrics grade, Central sync, Network connectivity, Auto-discovery, Daily change report collector, Multi-account, Application Signals), app registration, the job history and resource cleanup (`installer/cleanup.sh`) are also here |
| AI incident response | `ai-agent/` | The AI stack deployment screen creates six stacks in order (`ai-deployer` → `bootstrap` → `gateway` → `harness` → `executor` → `workflow`; with service investigation turned on, `appsignals-mcp` is added before `workflow`, which makes seven). After that you investigate DBs and approve actions, see the status of the target DBs, and view applications (Application Signals) and investigate services |
| Central management | `central-console/` | Manages collection intervals, collection scripts, daily settings, SNS notifications, per-action policies, monitored targets and AI analysis thresholds in the order change draft → approval → save, and shows the management status and the configuration changes · audit log |

The screens are available in Korean and English. The language you choose in the top menu is saved in the browser, and the console opens in Korean the first time. When you choose English, not only the menus and descriptions but also the job logs, the AI investigation results, and the Grafana dashboards installed by a deployment started from that screen are in English.

### Supported DB engines

| Engine | Monitoring | AI investigation | Approved actions |
|---|---|---|---|
| Aurora MySQL · RDS MySQL | ✅ | ✅ | ✅ |
| Aurora PostgreSQL · RDS PostgreSQL | ✅ | ✅ | ✅ (PostgreSQL 17 or later) |
| RDS SQL Server | ✅ | ✅ (AWS metrics · logs · Performance Insights) | — |
| ElastiCache (Valkey · Redis) | ✅ | ✅ (AWS metrics · logs) | — |
| RDS Oracle | ✅ | — | — |
| DynamoDB | ✅ (CloudWatch metrics) | — | — |

The AI investigates only DBs in the same account and Region as this console. Actions run only on DBs where an action account was created when the AI stack was deployed (read replicas excluded), and a person approves each one before it runs.

## Where the three modules meet

- **Central management manages the installation the wizard deployed.** The host assembles a managed workspace from the deployment source in `installer/` and the tools at the repository root (`scripts/`, `central-console/`, `ai-agent/`), and binds it to the wizard's installation record. Collection intervals and the placement of collection scripts are saved and then published to the cluster with Apply to operations. Running Apply to operations from the console is off by default. Setting the stack parameter `CentralOptionsJson` to `["--enable-live-writes"]` turns it on; while it is off, the screen shows the command to run on the host. Details are in [Binding central management](unified-console/host/CENTRAL_BINDING_en.md).
- **The AI investigates the DBs this console monitors.** It investigates the DBs registered in the installation wizard and the DBs that auto-discovery attached collectors to, and follows changes of the monitored targets without redeploying the AI stack (up to 200). DBs in another account or Region, Oracle, DynamoDB, and Multi-AZ DB clusters that are not Aurora are not investigated even when they are monitored. Action accounts are created on one DB per engine for MySQL and PostgreSQL, and you can add up to 4 more DBs in total (also after deployment, and you can remove them again). An environment whose monitoring was not installed by this console chooses its investigation targets by a name prefix ([AI stack deployment guide](ai-agent/AI_STACK_DEPLOYER_en.md)).
- **The AI reads metrics from Amazon Managed Service for Prometheus.** The wizard's "Inside EKS" backend also sends the same DB metrics to an AMP workspace through "Metric mirror for AI incident response" (on in new installations).
- **AI analysis thresholds** (Central management menu) are read by the trigger that runs on the host (`ai-agent/trigger`), which starts the AI stack's investigation workflow when a threshold is exceeded.
- **The daily change report collector is installed by Install · deploy and configured by Central management.** When you turn it on with the installer console add-on (or `monitoring.daily_reporting` in `config.yaml`), `deploy.sh` deploys the collector (`ai-agent/daily/`, Deployment `ai-daily-reporting`) and the S3 · KMS · SNS · IRSA role for the reports, and leaves the binding file `installer/.generated/daily-reporting-binding.json`. Central management uses this file to check the storage, topic and Secret scope, and sets the DBs to report on, the recipients and the time. The installation steps are in the "Daily change report collector" section of the [installer console README](installer/console/README_en.md).

## Sign-in and permissions

The console stack creates a Cognito user pool and five groups. A user in no group can only view and request investigations.

| Group | What it allows |
|---|---|
| (none) | Viewing the screens, starting AI investigations and asking questions |
| `dbops-installers` | Changes in the Install · deploy menu, deploying and removing the AI stack |
| `dbops-approver` | Approving the actions the AI proposes |
| `dbops-central-editor` | Writing change drafts in Central management |
| `dbops-central-approver` | Approving change drafts in Central management |
| `dbops-central-admin` | Writing, approving and saving change drafts in Central management |

The first user `admin`, created with the stack, is in `dbops-approver`, `dbops-installers` and `dbops-central-admin`.

## Directories

| Path | Contents | Read first |
|---|---|---|
| `unified-console/` | Unified entry point (`run.py`), assembly of the central workspace (`central_workspace.py`), console host template and release packaging (`host/`), workshop guide (`workshop/`) | [README](unified-console/README_en.md), [Packaging](unified-console/host/PACKAGING_en.md), [Workshop](unified-console/workshop/README.md) (Korean) |
| `installer/` | Monitoring installer: `deploy.sh`, `cleanup.sh`, installer console (`console/`), its own collection definitions, dashboards and add-ons. It used to be a separate repository, so it has its own documents and tests | [README](installer/README_en.md) |
| `ai-agent/` | AI console (`console/`, screen source in `console/web/`), AI stack (`bootstrap/`, `gateway/`, `harness-project/`, `executor/`, `workflow/`), diagnosis tools (`tools/`, `diagnostics/`, `promql/`), threshold trigger (`trigger/`), daily collection and the daily change report collector (`daily/`), Application Signals MCP (`appsignals-mcp/`) | [Runbook](ai-agent/RUNBOOK_dbops-agent_en.md), [AI stack deployment](ai-agent/AI_STACK_DEPLOYER_en.md), [Application Signals](ai-agent/APPLICATION_SIGNALS_en.md) |
| `central-console/` | Central management server (`dbops_console/`), screen source (`peer-web/` — the unified console bundle uses it), diagnosis and action catalog (`data/`) | [README](central-console/README_en.md) |
| `scripts/` | Tools used by Central management: central publishing (`central-sync.sh`), custom metric generators, libraries for collection intervals, targets and daily collection (`lib/`) | — |
| `custom-metrics/`, `alerting/`, `prometheus/`, `dashboards/`, `auto-discovery/`, `multi-account/` | Collection definitions, alerts, recording rules and example manifests on the root side. `installer/` has directories with the same names, and those are what the wizard actually deploys | [Document index](docs/db-monitoring-document-index_en.md), [Collector boundaries](custom-metrics/COLLECTOR_SYNC_NOTES_ko.md) (Korean) |
| `dynamodb/`, `ha-config/`, `helm-charts/` | Examples that exist only at the root: DynamoDB collection, exporter redundancy, exporter charts | [Exporter redundancy](ha-config/README.md) (Korean) |
| `workshop-scenarios/`, `tools/` | Scenario 07 for integration testing (a lock blocking chain) and the tool that runs it | [Running scenario 07](docs/workshop-loadgen-cli_ko.md) (Korean) |
| `image/`, `manifests/`, `config/` | Image, manifests and example settings for deploying the central management console separately inside EKS (`scripts/deploy-management.sh`). The unified console host does not use this deployment | [Deployment guide](docs/README_en.md) |
| `docs/` | Per-engine collection descriptions, diagnosis guides, comparison material | [Document index](docs/db-monitoring-document-index_en.md) |

## What is not in this repository

The lab path that **creates** sample infrastructure, and the screens that go with it, are not included.

- One-click deployment and cleanup scripts at the root (`deploy-all.sh`, `cleanup.sh`, `Makefile`), sample VPC · DB · EKS templates, sample DB seeds
- Fault scenarios of a sample API, a fault injection screen in the console, prevention and recurrence analysis screens
- The lab scenarios of `workshop-scenarios/` other than scenario 07

The small sample service the workshop guide uses (`unified-console/workshop/files/shop-sample.yaml`) is included for the Application Signals lab. If you need EKS or network templates, see `installer/infrastructure/`, which the installer uses.

## Structure to know

- **There are two copies of the collection definitions.** The root (`custom-metrics/` and so on) and `installer/` have directories with the same names. The wizard deploys the ones in `installer/`, and Central management renders that source with the generators at the root and publishes it. This repository has no script that deploys the root-side definitions in one go.
- **There are two ways to connect the AI.** The unified console uses the stacks that the AI stack deployment screen creates. `ai-agent/lambda/`, `ai-agent/eventbridge/` and the installer's AI add-on (`installer/ai-agent/`) are the earlier way, which specifies an AgentCore Runtime ARN directly, and they do not appear in the unified console menu. `ai-agent/setup/` holds the deployment script of the earlier way together with the tools the daily change report collector uses.
- **If you run the central management console on its own against the repository root, outside the unified console,** it reads the root tree as the management source. In that case the items the root deployment script used to apply (environment variable rows of the platform settings, alert durations, monitoring exclusions, the auto-discovery scope) are blocked from saving or shown read-only.

## Workshop guide

`unified-console/workshop/` is the source of the [public workshop page](https://d31cbprld1nms3.cloudfront.net/en/index.html). It has nine chapters, from chapter 0 (preparation) to chapter 8 (cleanup), and the Korean (`pages/`) and English (`pages/en/`) text each come with 119 pictures of the real screens. How to build (`build.py`) and publish (`publish.py`) it, and the basis on which the pictures were taken, are in the [workshop README](unified-console/workshop/README.md) (Korean).

## Running scenario 07 (integration test)

The console has no screen that generates load. Run it in a terminal from the repository root. Install the idle load generator once, then run case 07 for MySQL and PostgreSQL for a limited time (180–1800 seconds).

```bash
export CTX="$(kubectl config current-context)"
python3 scripts/integration/loadgen_setup.py plan --account "$AWS_ACCOUNT_ID" --region "$AWS_REGION" \
  --cluster "$EKS_CLUSTER_NAME" --context "$CTX" --mysql-cluster "$MYSQL_CLUSTER_ID" --postgresql-cluster "$PG_CLUSTER_ID"
python3 scripts/integration/loadgen_setup.py apply <the same arguments>
python3 tools/loadgen.py plan --account "$AWS_ACCOUNT_ID" --region "$AWS_REGION" --cluster "$EKS_CLUSTER_NAME" \
  --context "$CTX" --engine mysql --cases 07 --seconds 600 --state runs/mysql-07
python3 tools/loadgen.py start   --state runs/mysql-07 --confirm-db "<the host that plan printed>"
python3 tools/loadgen.py inspect --state runs/mysql-07
python3 tools/loadgen.py stop    --state runs/mysql-07
```

For PostgreSQL use `--engine postgresql --state runs/pg-07`. The prerequisites and how to check each step are in [Scenario 07 load generator](docs/workshop-loadgen-cli_ko.md) (Korean).

## Tests

The tests below are offline tests that run without AWS credentials. They need `pytest`, and `ai-agent/tests` also needs the packages in `ai-agent/requirements.txt` (`numpy` and others).

```bash
python3 -m pytest -q unified-console/host/tests unified-console/tests     # host, packaging, entry point
python3 -m pytest -q unified-console/workshop/tests                       # workshop guide (including the structure comparison of the two languages)
python3 -m pytest -q central-console/tests                                # central management
python3 -m pytest -q ai-agent/console/tests ai-agent/workflow/tests       # AI console, workflow
(cd ai-agent && python3 -m pytest -q tests)                               # diagnosis tools, trigger
(cd ai-agent/appsignals-mcp && python3 -m pytest -q tests)                # Application Signals query tools
python3 -m pytest -q scripts/tests                                        # root scripts and libraries
python3 -m pytest -q installer/scripts/tests                              # installer scripts
(cd installer/console && python3 -m pytest -q tests)                      # installer console
(cd ai-agent/console/web && npm ci && npm test)                           # AI screen models, English dictionary of the screen texts
(cd installer/console/web && npm ci && npm test)                          # installer screens
```

- `scripts/tests` and `installer/scripts/tests` contain files with the same names, so run them separately, not in one command.
- `ai-agent/gateway/test_gateway.py` is a check tool that calls a deployed stack. Running `pytest` over the whole of `ai-agent` at once makes this file call AWS, so run the paths above.
- `installer/console/tests` has one test that calls the `aws` command as it is. Run it in an environment without AWS credentials.

## Releases and updates

Build the release package by running `npm ci && npm run build` in `ai-agent/console/web` and then `python3 unified-console/host/package.py --output <path outside the repository>`. To update a console stack you already created, replace the template with the one of the new release in CloudFormation and set the two values `ArtifactUrl` and `ArtifactSha256` to those of the new release. The steps are in [Packaging](unified-console/host/PACKAGING_en.md) and [Install the unified console](unified-console/host/QUICK_CREATE_en.md).

## Operational notes

- If you monitor more than 50 targets, consider Prometheus `hashmod` sharding: [`prometheus/target-sharding-guide.yaml`](prometheus/target-sharding-guide.yaml). The installer deploys a single Prometheus; this file is reference material for splitting it yourself.
- Pass DB credentials by reference, not by value (`password_secret_arn` in `installer/config.example.yaml`). A Secrets Store CSI example is in [`installer/infrastructure/secrets-store-csi.yaml`](installer/infrastructure/secrets-store-csi.yaml) (a reference template; `deploy.sh` does not apply it).
- Keep the IAM permissions of the collector Pods and of the AI stack (Lambda, AgentCore, Step Functions) separate, and put changes through human approval (HITL).
- See [SECURITY.md](SECURITY.md) for the security policy and the rules for example values, and [CONTRIBUTING.md](CONTRIBUTING.md) for how to contribute.

## License

MIT-0 (MIT No Attribution). [LICENSE](LICENSE), [THIRD-PARTY-LICENSES.md](THIRD-PARTY-LICENSES.md)

## Contributors

- Deokhyun Lee (@deokhyun) - Database Specialist SA, AWS Korea
- Jaeyoung Ha (@jyoungha) - Solutions Architect, AWS Korea
- Hyeonsu Park (@hyeonsup) - Solutions Architect, AWS Korea
