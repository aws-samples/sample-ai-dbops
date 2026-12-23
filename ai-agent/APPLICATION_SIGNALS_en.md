# Application Signals operations guide (AI incident response)

[한국어](APPLICATION_SIGNALS_ko.md) | **English**

This is the deployment, verification and cleanup procedure for using the Application Signals screen under "AI incident response" in the unified console and for starting AI investigations on instrumented application services.

This repository has no sample services and no fault scenarios. The view screen shows the services that the cluster reports as they are, and an AI investigation can be started only on a service registered as an investigation target.

**In the unified console, you turn it on from the screen.** When you turn on **Service investigation (optional)** in step 3 of the "AI incident response › AI stack deployment" wizard, choose the namespace and services, and deploy, the deployment job does section 4 (MCP runtime, check, Gateway target), section 5 (application branch of the workflow) and section 3 (list of services to investigate) below in one go. There is nothing to run on a workstation. The order and conditions are in [section 9 of the AI stack deployment guide](AI_STACK_DEPLOYER_en.md#9-service-investigation-application-signals-mcp-stack). Install the add-on and register the apps before that, in the [Install · deploy] menu.

Sections 3 to 5 below are **the manual procedure on a workstation**. Use it in an environment where the AI stack was deployed without the unified console, or when you want to check each step yourself as you go. Do not mix the two methods: if an `<ENV>-appsignals-mcp` stack created from a workstation exists, the console's service investigation switch does not turn on. Change a stack that the console created only through the console's deployment, and do not run the workstation `deploy.sh` on it (the console tells whether the stack is its own by the CloudFormation-only role and its own deployment record).

> **Status of this document.** The workstation commands in sections 3 to 5 were confirmed with the offline tests ([9. Offline tests](#9-offline-tests)). They have not been confirmed by running them from start to finish in this exact order in a real environment.

## 1. Components

| Component | What it does | Location | When it is needed |
|---|---|---|---|
| Console screen | "Applications (Application Signals)": services · dependencies · SLOs · traces, starting a service investigation | `ai-agent/console/` | Always (viewing works without the AI stack) |
| Add-on · app registration | Installs the CloudWatch Observability add-on on the cluster and sets instrumentation annotations on workloads | Console [Install · deploy] → [Add-ons], [App registration (Application Signals)] (`installer/app-signals/`) | To make services report metrics |
| MCP server | 12 Application Signals query tools on AgentCore Runtime. The Gateway target name is `appsignals`. In the unified console, "Service investigation" of AI stack deployment creates it | `ai-agent/appsignals-mcp/` | AI investigation |
| Workflow | An application branch (`App*` states) in the same state machine. The target ID is `svc-<service>` | `ai-agent/workflow/` | AI investigation |

What is left as is:

- The states, prompts and allowed tools of DB incidents. The application branch splits off by adding one rule to `RouteIntake`, and it does not reach the plan, approval and execution steps. If the cause is found, the result is a recommendation (`Recommendation only`); otherwise it is one of `Healthy`, `Data insufficient` and `Escalate`.
- The Gateway stack and the existing target `diag`, and the Harness, Executor and Bootstrap stacks.

Also note:

- The three Lambda functions of the workflow (steps, approval, session read) share one code bundle. When you deploy the workflow, all three change to the new bundle.
- Application Signals tells you only **where** a call failed. Check a cause inside the DB in the DB investigation that the report points to.
- The language of the investigation results follows the screen language (Korean or English) of the person who started the investigation.

## 2. View screen

It works when an EKS cluster name is set in the console (unified console: stack parameter `EksClusterName`; local run: `DBOPS_EKS_CLUSTER`). In the unified console, if this value is empty, the EKS cluster deployed by this console's installation wizard is used. All services that report Application Signals metrics in that cluster appear in the list, regardless of namespace.

If no services are shown, install Application Signals in the console under [Install · deploy] → [Add-ons], and set the language for the workloads to instrument under [App registration (Application Signals)]. They appear 5 to 10 minutes after requests start to come in.

An item whose value was not collected is shown as "Not collected", not as 0.

## 3. Register services as investigation targets

An AI investigation can be started only on the services written in `ai-agent/workflow/app_services.json`. The console and the workflow build read the same file. The default in the repository is an empty list. In an environment deployed from the unified console with service investigation on, do not edit this file by hand. The deployment job fills in the list in its working copy and builds, and the console reads the list written in the state directory.

```json
{"version": 1, "namespace": "<namespace>", "target_prefix": "svc-",
 "services": [
  {"name": "<service name>", "depends_on": ["<another registered service that this service calls>"], "stores": ["<description of a data store it uses>"]}
 ]}
```

- `namespace`: the one Kubernetes namespace where the services are. It must be the same as the namespace in `APP_SIGNALS_ENVIRONMENT` (`eks:<cluster>/<namespace>`).
- `name`: the service name shown in Application Signals. The target ID with `svc-` prepended must be 63 characters or fewer, of letters, digits and hyphens.
- `depends_on`, `stores`: reference information passed to the investigation prompt as "declared configuration". They are not measured values, and the agent cites them only after confirming them with a tool. You can leave them empty.

After you change the list, build and deploy the workflow again ([5. Workflow](#5-workflow)), and build and upload the console release again. While the list is empty:

- The view screen works as before. [Start investigation of this service] in the service details is disabled, with the reason "This service is not registered as an investigation target".
- A workflow build that was given `APP_SIGNALS_ENVIRONMENT` stops. This is because building with an empty list would silently drop the application branch.

## 4. MCP runtime and Gateway target

Deploy the runtime first and turn on the target later.

```bash
export APP_SIGNALS_ENVIRONMENT=eks:<cluster>/<namespace>
ENABLE_GATEWAY_TARGET=false bash ai-agent/appsignals-mcp/deploy.sh
python ai-agent/appsignals-mcp/smoke.py --stack --calls <call list file> --out <directory outside the repository>
```

`APP_SIGNALS_ENVIRONMENT` is the environment that the tools can work with (separate several with commas), and you must give it for a new stack. `calls-sample.json` is an example that shows the format of the call list. Make a copy with the service names changed to your registered services and use that. What to check: 12 tools; allowed calls succeed and calls that point outside the allowed environment are rejected with `APPSIGNALS_TOOL_ERROR`; the results contain no account ID, private address or DB host name.

```bash
ENABLE_GATEWAY_TARGET=true bash ai-agent/appsignals-mcp/deploy.sh plan
ENABLE_GATEWAY_TARGET=true bash ai-agent/appsignals-mcp/deploy.sh
python ai-agent/gateway/test_gateway.py list
```

`plan` shows whether the only resources added are two, the target and the role policy. If you redeploy without giving `ENABLE_GATEWAY_TARGET`, the stack's current value is kept. To remove the target, specify `false` explicitly. The other options are in [appsignals-mcp/README.md](appsignals-mcp/README.md) (Korean).

A change set that modifies the runtime also shows `Modify McpLogGroup` with `Replacement=Conditional`. This is because the log group name is made from the runtime ID. If the runtime is not replaced (`McpRuntime` is `Modify`, `Replacement=False`), the log group also stays as it is. Do not execute a change set in which the runtime is replaced.

## 5. Workflow

```bash
export APP_SIGNALS_ENVIRONMENT=eks:<cluster>/<namespace>
bash ai-agent/workflow/deploy.sh
```

`build.py` adds the `svc-*` targets and the application branch only when `APP_SIGNALS_ENVIRONMENT` is set. **If you redeploy the workflow without this variable, the branch is silently dropped** (`deploy.sh` always rebuilds). In that state, the console's service investigation answers with `workflow_not_ready`.

After deployment, check with two investigations.

1. Start one DB investigation from the console. The execution history must go `RouteIntake → HealthCheck` and must not enter the `App*` states.
2. On the detail screen of a registered service, click [Start investigation of this service]. It must use only `appsignals___` tools, and for a service with no problem it must end with `Healthy` or `Data insufficient`.

## 6. Switches

| Switch | Location | How to change |
|---|---|---|
| Cluster of the view screen | Console stack parameter `EksClusterName` (local: `DBOPS_EKS_CLUSTER`). If empty, the EKS cluster deployed by the installation wizard | Update the console stack |
| Services to investigate | `ai-agent/workflow/app_services.json` (service investigation in the unified console: the services chosen in the wizard) | Edit the file → deploy the workflow, console release (unified console: change in the wizard and redeploy) |
| Gateway target `appsignals` | MCP stack parameter `EnableGatewayTarget` | `ENABLE_GATEWAY_TARGET=true\|false bash ai-agent/appsignals-mcp/deploy.sh` |
| Application branch | Workflow build variable `APP_SIGNALS_ENVIRONMENT` | `bash ai-agent/workflow/deploy.sh` with the variable set |
| Control paths to exclude from the investigation evidence | MCP stack parameter `ExcludedOperationPaths` (runtime environment variable `APPSIGNALS_EXCLUDED_OPERATION_PATHS`) | `APP_SIGNALS_EXCLUDED_PATHS=<path> bash ai-agent/appsignals-mcp/deploy.sh`. The default is `/chaos`. To exclude nothing, use `none`. A deployment from the unified console does not pass this value (a new stack gets the default, an existing stack keeps its current value) |

## 7. When the screen is empty or an investigation does not start

| What you see | Meaning | Where to check |
|---|---|---|
| No monitoring cluster is selected | The console has no EKS cluster name | Console stack parameter `EksClusterName` |
| No services are reporting yet | No service reports metrics in that cluster | Add-on installation, app registration, and whether the services receive requests |
| [Start investigation of this service] disabled: This service is not registered as an investigation target | The service is not in the list of services to investigate, or the namespace differs | Unified console: Service investigation in the [AI stack deployment] wizard. Workstation: [3. Register services as investigation targets](#3-register-services-as-investigation-targets) |
| [Start investigation of this service] disabled: The AI agent is not configured yet | There is no AI stack | Console [AI stack deployment] |
| Service investigation: `workflow_not_ready` | The workflow has no application branch | [5. Workflow](#5-workflow) |
| `APPSIGNALS_TOOL_ERROR` in the investigation result | A tool call was rejected or failed (outside the allowed environment, time range exceeded and so on) | The tool call details of the incident, the runtime log |

## 8. Cleanup

Pay attention to the order. **Before you remove the Gateway target or delete the MCP stack, first take the application branch out of the workflow.** Otherwise the `App*` states call tools that no longer exist. In an environment created with service investigation of the unified console, when you turn off service investigation in the wizard and redeploy, the console does steps 1 and 2 in this order (when the AI stack is removed, the MCP stack is deleted first). The table below is the procedure for an environment created from a workstation.

| # | What to do | How |
|---|---|---|
| 1 | Take the application branch out of the workflow | `bash ai-agent/workflow/deploy.sh` without `APP_SIGNALS_ENVIRONMENT`. After that, the console's service investigation answers with `workflow_not_ready` |
| 2 | Delete the MCP target and stack — **before the Gateway and Bootstrap stacks** | `ENABLE_GATEWAY_TARGET=false bash ai-agent/appsignals-mcp/deploy.sh`, then `bash ai-agent/appsignals-mcp/deploy.sh cleanup` |
| 3 | Delete the objects under `appsignals-mcp/` in the artifact bucket | The commands below |
| 4 | (Optional) Remove the add-on | Console [Install · deploy] → [Add-ons] |

If you skip step 2 and delete the Gateway or Bootstrap stack, the deletion is blocked because the MCP stack references that stack's Exports.

Versioning is on for the artifact bucket, so the prefix is actually emptied only when you delete **all versions and delete markers** under it. Read the bucket name from the `<ENV_NAME>-ArtifactsBucket` Export.

```bash
BUCKET=$(aws cloudformation list-exports --query "Exports[?Name=='$ENV_NAME-ArtifactsBucket'].Value" --output text)
aws s3api list-object-versions --bucket "$BUCKET" --prefix appsignals-mcp/ --query '{Objects: [Versions, DeleteMarkers][][].{Key: Key, VersionId: VersionId}}' --output json > <outside the repository>/appsignals-mcp-versions.json
aws s3api delete-objects --bucket "$BUCKET" --delete "file://<outside the repository>/appsignals-mcp-versions.json"
```

Open the list file first and check that all keys start with `appsignals-mcp/`, and then delete. If `Objects` is an empty list, do not run the delete command. Up to 1,000 objects can be deleted at a time, so if there are more, split them and repeat.

What remains: the metrics and X-Ray traces that Application Signals already collected (30 days), the Journal records of application incidents, and the console screen (it shows an empty state when there are no services).

## 9. Offline tests

Module names overlap between products, so run each suite in a **separate process**.

| Suite | Command (from the repository root) |
|---|---|
| Workflow | `cd ai-agent/workflow && python -m pytest tests -q` |
| Console | `cd ai-agent/console && python -m pytest tests -q` |
| Frontend | `cd ai-agent/console/web && npm ci && npm test && npm run build` |
| Console host | `python -m pytest unified-console/host/tests -q` (set `CFN_GUARD` to the cfn-guard path to also run the guard rules) |
| MCP server | `cd ai-agent/appsignals-mcp && python -m pytest tests -q` |
| Add-on scripts | `python installer/scripts/tests/app_signals_wiring_test.py`, `cd installer/app-signals/rca && python -m pytest tests -q` |
