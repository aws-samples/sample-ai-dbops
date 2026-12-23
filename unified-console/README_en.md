# Unified DB operations console

[한국어](README_ko.md) | **English**

`unified-console/run.py` starts the three modules together, and they share the Cloudscape screens, theme, and sign-in of `ai-agent`. You go to each function from the **Install · deploy**, **AI incident response**, and **Central management** groups in the left menu. The three functions open inside the same screen, and you do not sign in to Central management separately.

| Menu group | Screens | Code that runs |
|---|---|---|
| Install · deploy | Installation overview, Installations · add-on status, Base deployment wizard, Create monitoring accounts, Add-ons, App registration (Application Signals), Deployment job history, Resource cleanup | `installer/` |
| AI incident response | AI stack deployment, DB instance investigations, Target DBs, Applications (Application Signals) | `ai-agent/` |
| Central management | Management status, Monitoring by DB engine, Accounts · Regions, Collection intervals, Daily settings · schema collection, SNS notifications, Collection scripts, Per-action policies, Register monitored targets, AI analysis thresholds, Diagnosis · action catalog, Executions · post-action reports, Configuration changes · audit log | `central-console/` |

![Operations workspace. It shows the connection status of the three groups and the left menu. This is the screen before the AI stack is deployed.](workshop/assets/en/01-home-1.png)

- Under **Add-ons** there is a submenu for each add-on, and each add-on uses one screen: Custom metrics grade, Central sync, Network connectivity, Auto-discovery, Daily change report collector, Multi-account, Application Signals (app instrumentation).
- The installer's "AI agent" add-on does not appear in the unified console menu (it appears in the add-on list only if you already installed it with this console). You deploy the stack for AI incident response on the **AI stack deployment** screen.
- In the language menu on the top bar (globe icon), choose `한국어` or English. The language is Korean at first. The language you choose is saved in the browser, and the screen reloads. The English text is in the dictionaries of the three screen sources (`ai-agent/console/web/src`, `installer/console/web/src`, `central-console/peer-web/src`): `i18n-en.js` for screen text, `i18n-server-en.js` for text the server produces, and `installer/console/web/src/i18n-log-en.js` for installation job logs. A sentence that is not in the dictionaries appears in Korean. An AI investigation started on the English screen also has its result written in English.

For an AWS account you use for the first time, follow [Install the unified console with one CloudFormation stack](host/QUICK_CREATE_en.md). When you upload the release's `quick-create.json` to CloudFormation, the console host, the Cognito sign-in, and the HTTPS address are created. After you open the console, choose the DBs to monitor and the EKS and collection options in the **Base deployment wizard**, and deploy the AI stack in **AI stack deployment**. An existing monitoring stack is not a prerequisite for installing the console.

If you already have the monitoring infrastructure and the AI stack, see [Deploy the unified console on existing infrastructure](host/DEPLOYMENT_en.md). The source of the hands-on guide that follows the screens is in `workshop/` (Korean text in `pages/`, English text in `pages/en/`, build with `build.py`, publish with `publish.py`; see the [workshop README](workshop/README.md) (Korean) for details). Sections 1 to 3 below describe how to run the console locally.

## 1. Prepare the environment

On Linux or macOS with Python 3.11 or later, Node.js 20 or later with npm, and an AWS profile, open the top-level folder of the repository.

```bash
python3 -m venv .venv
.venv/bin/python -m pip install -r unified-console/requirements.txt
cd ai-agent/console/web
npm ci
npm run build
cd ../../..
```

You build the screens only once, in `ai-agent/console/web`. This build bundles the screen sources of installation (`installer/console/web/src`) and Central management (`central-console/peer-web/src`) together. If the build output (`ai-agent/console/web/dist/index.html`) does not exist, `run.py` does not start.

Installation jobs need `aws`, `kubectl`, `eksctl`, `helm`, `python3`, and `jq`. `yq`, `dbops-mysql`, `psql`, `sqlcmd`, and `redis-cli` are shown as optional tools. **Tools on this host** on the Installation overview screen checks the commands on the host that runs the console, not on the PC that runs the browser. Prepare the host setup and IAM permissions in `installer/console/QUICK_START_en.md`, and then deploy.

## 2. Open the three functions together

Replace the values with the name of your existing AWS profile and the Region to use. `ENV_NAME` is the prefix of the AI stack names (`<ENV_NAME>-workflow` and so on), and `INFRA_PREFIX` is the CloudFormation export prefix of the existing monitoring infrastructure. If you do not set them, `ENV_NAME=dbops-agent`, `INFRA_PREFIX=integrated-db-monitoring`, and `AWS_REGION=us-east-1` are used.

```bash
export AWS_PROFILE=my-workshop
export AWS_REGION=ap-northeast-2
export ENV_NAME=dbops-agent
export PATH="$PWD/.venv/bin:$PATH"
python unified-console/run.py --port 8790 --open
```

Open the address shown in the terminal (`http://127.0.0.1:<port>/#token=…`). A local run uses a one-time access token created at startup and listens only on `127.0.0.1`. It does not look at Cognito groups, and it runs with the permission to run installations and the Central management admin permission.

The console starts even without an AI stack. You can use Install · deploy and Central management as they are, and the AI screens show a notice that they are not connected. When you finish the deployment on the **AI stack deployment** screen, the console connects to AI in place, without restarting. To not attempt the AI connection at all, start the console as follows.

```bash
python unified-console/run.py --skip-agent --port 8790 --open
```

A console started with `--skip-agent` does not connect even if you deploy the AI stack, so to use AI, restart it without this option. An AI connection failure is not shown as an empty investigation list or as a normal status.

Lookups on the Applications (Application Signals) screen are turned on when an EKS cluster deployed with this console's wizard exists or when you set `DBOPS_EKS_CLUSTER=<cluster name>`.

## 3. Set the managed targets and permissions

Even though the three screens use the same sign-in and menu, ownership of the AWS resources is not merged.

- Install · deploy runs `deploy.sh` and `cleanup.sh` in `installer/`. Drafts, generated settings, and job history are kept in `installer/` in the state folder (default `.unified-console/installer/`).
- Central management reads the folder given with `--central-repo` (default: the repository root) as the managed source, and shows the source it manages at the top of the screen. In this default run it is not connected to the configuration deployed with the installation wizard. To make the wizard's deployment the managed target, as on the console host, set `--central-repo` to a folder outside the repository together with `--central-bind-installer`. The managed workspace is assembled in that folder ([Connecting Central management to the installation wizard's deployment](host/CENTRAL_BINDING_en.md)).
- AI connects to the AI stack determined by `ENV_NAME`, `INFRA_PREFIX`, and the AWS Region. For a stack deployed with the **AI stack deployment** screen, it connects with the prefix set on that screen. Depending on the method chosen in the deployment wizard, the investigation targets are either "DBs monitored by this console" or "DBs whose names start with the prefix". On a console host deployed with the "DBs monitored by this console" method, the console rereads the monitored targets every 2 minutes and updates the list of investigation targets. In a local run this periodic update does not run. For details, see the [AI stack deployment guide](../ai-agent/AI_STACK_DEPLOYER_en.md).
- `run.py` also starts the trigger manager (`ai-agent/trigger/hostd.py`) that evaluates the **AI analysis thresholds** of Central management. Its state is kept in `trigger/` in the state folder, and its log in `trigger-supervisor.log`. With `--skip-trigger`, it is not started.
- You turn on the Daily change report collector in **Add-ons → Daily change report collector**, and `installer/deploy.sh` deploys it. When the deployment finishes, the binding file `installer/.generated/daily-reporting-binding.json` (mode 0600) remains, and Central management uses this file to check the report storage, topic, and Secret scope. On the console host, `installer/.generated/` is linked to `/var/lib/dbops-unified/installer-generated`, so it remains even when the code is updated, and the host copies this file to `.dbops-state/` in the central workspace. The installation procedure is in the [installer console README](../installer/console/README_en.md).

You can set separate AWS profiles for installation and Central management.

```bash
python unified-console/run.py \
  --installer-profile monitoring-installer \
  --central-profile monitoring-operator \
  --central-repo /path/to/central-workspace \
  --state-dir /path/to/persistent-console-state
```

`--central-repo` needs a working folder that contains `scripts/lib/dbops_manual` and `custom-metrics/monitoring-config.yaml`, which Central management uses. If you point it at `installer/` as is, the console refuses to run because this library is missing.

Real AWS lookups and applying changes in Central management are turned on with the Central management run options that you pass through `--central-options`. The value is a file that contains a JSON array of options. For example, to turn on real lookups:

```bash
printf '%s\n' '["--enable-live"]' > central-options.json
python unified-console/run.py --central-options central-options.json
```

The accepted options are `--enable-live`, `--enable-live-writes`, `--metrics-origin`, `--health-*` (lookup sources), `--diagnosis-config`, `--execution-region`, `--approval-table`, `--journal-log-group`, `--action-report-dir`, `--action-report-s3`, and `--require-independent-approval`. Set `--enable-live-writes` together with `--enable-live`, and `--approval-table` and `--journal-log-group` together with `--execution-region`. Even when applying to operations is turned on, the Central management steps of creating, approving, and saving a change draft remain. For the AMP/EKS used for status collection, the diagnosis model, and the execution approval table settings, follow the [Central management guide](../central-console/README_en.md).

## 4. Shared Cognito authentication

On the console host (the EC2 instance created with `host/quick-create.json` or `host/console-host.json`), `host/runtime-start.py` reads the host settings (`/var/lib/dbops-unified/host.json`), sets `AWS_REGION`, `ENV_NAME`, `INFRA_PREFIX`, and `WEB_CONFIG_PARAM` (`/<EnvName>/console-web/config`), and runs the console as follows.

```bash
python unified-console/run.py --web --port 8790 \
  --state-dir /var/lib/dbops-unified/modules \
  --central-repo /var/lib/dbops-unified/central-source \
  --central-options /var/lib/dbops-unified/central-options.json \
  --central-bind-installer
```

`--web` runs only with the host's instance role. If `AWS_PROFILE`, `AWS_DEFAULT_PROFILE`, or access key environment variables are set, it refuses to start, and it also does not start without `WEB_CONFIG_PARAM`.

External traffic enters along the path CloudFront → streaming REST API → private NLB → nginx on the host (8800) → console (`127.0.0.1:8790`). nginx rejects with 403 any request that lacks the origin secret header that CloudFront adds. The installation and Central management module servers listen only on random loopback ports, and they verify the console's requests with a secret value in a 0600 file created at run time. Use the unified host deployment guides ([install with one stack](host/QUICK_CREATE_en.md), [deploy on existing infrastructure](host/DEPLOYMENT_en.md)), not the AI-only `ai-agent/web/deploy.sh`.

| Cognito group | Permissions |
|---|---|
| No group | View screens, start AI investigations and ask questions, Central management viewer |
| `dbops-installers` | Configure, run, stop, and clean up in Install · deploy; deploy and remove the AI stack |
| `dbops-central-editor` | Central management editor (writes change drafts) |
| `dbops-central-approver` | Central management approver (approves change drafts) |
| `dbops-central-admin` | Central management admin (writes and approves change drafts, saves the configuration, applies to operations) |
| `dbops-approver` | Approves AI actions (the group name is the value of the stack's `ApproverGroup` parameter) |

If you are in more than one Central management group, they apply in the order admin → approver → editor. The AI approval group does not grant installation or Central management permissions. Cognito groups are permissions for application functions and do not replace AWS IAM permissions.

The browser keeps only an HttpOnly session cookie, and the tokens stay in server memory. So when the console service restarts, you sign in again. The CSRF check and the approval audit log of Central management are kept, and when the sign-in session ends, API requests to all three modules are rejected.

## 5. Keep state and shut down

`Ctrl+C` stops the unified console process. The installation records (`installer/`), the Central management SQLite data (`central/console.sqlite3`), and the AI stack deployment records (`ai-deploy/`) in the state folder (default `.unified-console/`) remain. If you start again with the same state folder, you continue to see the records. Only one console can use a state folder. Allow access to the state folder only for the user that runs the console (0700), and do not commit it to Git.

The installation scripts also use `installer/.generated/` in the working folder (generated manifests, workspace ID, ownership markers, daily report binding). If you ran the deployment scripts in `installer/ai-agent/setup/` (the legacy way to set up the AI agent), the deployment marker files of that folder (`.trigger-deployed`, `.daily-deployed`) are also in the working folder. So for a local run, update the code in the same working folder and keep these files together with the state folder. You cannot restore installation ownership and all the operational configuration by copying only `.unified-console/` to a new folder. Also keep the configuration files you changed with Central management.

When an AWS deployment or cleanup job is running, first confirm on that screen that the job has finished. When the console shuts down, it stops the running local jobs and records their status, but creation or deletion that has already started in AWS is not rolled back.

## 6. Verify

1. In the **Operations workspace**, check the connection status of the three groups. "Connection configured" means that the server connection settings exist. Check the real AWS lookups and installation results on each screen.
2. In **Installation overview**, check the AWS account, Region, and tools, and in **Installations · add-on status**, open one installation and look at its add-ons and job history.
3. In **AI stack deployment**, check the stack status, and view **DB instance investigations** and **Target DBs**.
4. In **Central management**, check the managed target (or managed workspace) and the current central permission at the top of the screen, and then check the sequence Create change draft → Approve change draft → Save approved configuration. If the author approves their own change draft, it is recorded with a warning, and with the Central management option `--require-independent-approval`, approval by the same person is rejected.
5. In web mode, check that the API requires sign-in again after you sign out.

The installation details in Installations show whether each add-on is installed on the selected EKS cluster and its status.

![Installation details screen. It shows Add-ons of this installation and Add-ons registered in EKS.](workshop/assets/en/02-inst-3-detail.png)

The Central management screens show the managed target and the current permission at the top, and you change settings through the change draft → approval → save procedure.

![The Monitoring by DB engine screen of Central management, connected to the installation wizard's deployment](workshop/assets/en/06-ce-monitoring.png)
