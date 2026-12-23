# Unified console code bundle

[한국어](PACKAGING.md) | **English**

The code that goes onto the console host is a single archive file that `unified-console/host/package.py` creates. Build the common UI, and then run the packager from the repository root. The packager itself uses only the Python standard library and Git, and it makes no AWS calls and downloads no Python dependencies.

```bash
cd ai-agent/console/web
npm ci
npm run build
cd ../../..
python3 unified-console/host/package.py --output /tmp/dbops-unified-release
```

The output is one line of JSON that contains the paths of the archive file, the manifest, and the checksum file, plus the SHA256, the size, and the file count. If you omit `--output`, the files are created in `unified-console/host/build`. The name `unified-console-<SHA256>.tgz` is determined by the SHA256 of all bytes of the archive file. From the same source, executable permissions, and UI build result, the packager generates the same file regardless of file modification times. If an existing file with the same name has different content, the packager fails without overwriting it.

The files for the bundle are chosen from the files that Git tracks and the untracked files that Git does not ignore. Uncommitted changes in the working folder also go in as they are, so check the state of the working folder first when you create a release.

## What goes into the bundle

The structure inside the archive is the same as the repository.

```text
UNIFIED_MANIFEST.json             Per-file SHA256, size, and executable permission
unified-console/run.py            Common runner
unified-console/central_workspace.py   Assembles the central management workspace
unified-console/runtime_wiring.py      Host options that are wired into central management together
unified-console/requirements.txt  Python dependency list for local runs
unified-console/host/prepare.py   Host configuration and persistent state linking
unified-console/host/runtime-start.py  Starts the host services
unified-console/host/updater.py   Applies a verified new version, restores on failure
unified-console/host/install-mysql-client.py  Installs the host MySQL client
ai-agent/console/web/dist/        Common UI that contains the three areas
ai-agent/                        Code and default configuration for the AI console, AI stack deployment, policies, threshold trigger, and daily collection
central-console/console.py, dbops_console/, data/diagnostic_action_catalog.json  Central management server and the diagnostic and action catalog
scripts/, custom-metrics/, ...   Default sources that central management reads and applies
config/management.example.yaml   Central management configuration example
config/management.bootstrap-example.yaml  Central management initial configuration example
installer/                      Code that runs the base deployment, add-ons, and cleanup
installer/config.example.yaml   Installation configuration example
```

From the root, the `scripts`, `custom-metrics`, `alerting`, `prometheus`, `auto-discovery`, `multi-account`, `dynamodb`, `ha-config`, `manifests`, `dashboards`, `helm-charts`, `workshop-scenarios`, and `tools` folders and the license files go in. From `ai-agent/appsignals-mcp/`, only the files that the console's AI stack deployment uses (`deploy-console.sh`, the template, the build and check scripts, and the runtime source) go in, and the workstation `deploy.sh`, the tests, and the list of example calls are left out.

The Python runtime environment of the host (`/opt/dbops-runtime`) is created by the stack's boot script when the host is first created, and the script installs `boto3` and `PyYAML` at pinned versions. The PyMySQL that the host MySQL client (`dbops-mysql`) uses is installed by `install-mysql-client.py` with pinned hashes. Wheels are not included in this bundle. Tools such as kubectl, eksctl, Helm, yq, and DB clients, which individual runs of installation and central management need, are also installed by the boot script and the host preparation step.

The actual installation `config.yaml`, `.generated/`, `.console/`, the state DB, job logs, local credentials, and tests, documents, the workshop, node_modules, and development UI sources are excluded. Existing operational state is preserved separately and is not overwritten by the code bundle. Example configurations and the default policy and query files that the programs read are included. Dockerfiles are excluded, but `installer/auto-discovery/Dockerfile`, which the installation console needs to build images, and `ai-agent/daily/Dockerfile` of the daily change report collector are included. The daily report collector image uses `ai-agent/` as its build context, so the packager checks as required files (`DAILY_REPORTING_FILES`) the files that this Dockerfile COPYs (`ai-agent/daily/tls/install_rds_ca.py`, `ai-agent/daily/ca-trust/README.md`, `daily/*.py`, `daily/queries/`, `requirements.txt`), the `ai-agent/daily/reporting-iam-policy.json`, `ai-agent/setup/daily-reporting-install.py`, and `render-daily-reporting.py` that `installer/deploy.sh` uses, the `ai-agent/setup/daily-reporting-sync.sh` that central management uses when it publishes settings, and `ai-agent/config/ai-daily.yaml` and `daily-reporting.yaml`. The RDS CA bundle file is not put in the bundle; it is downloaded at image build time.

If a symbolic link, a special file, a file larger than 32MiB, content that looks like a credential, a missing required executable file, or a missing UI asset is found, the packager stops the creation. Review the sources and build results that go into the package before you deploy.

## Verification

Verification requires a Python environment that has boto3 and PyYAML, and the built common UI. It extracts an archive file built from the actual source into a temporary folder and, with AWS calls blocked, checks the three servers, the common UI, and the central management API.

```bash
python -m unittest discover -s unified-console/host/tests -v
```

## Apply a new bundle to an existing host

`unified-console/host/updater.py` changes the code of the host. The execution path differs by the template that created the host.

- **A host created with `quick-create.json`.** Update the stack with the `ArtifactUrl` and `ArtifactSha256` values of the new release (section 10 of the [new installation guide](QUICK_CREATE_en.md)). The stack sends a command to the host, which downloads the bundle, compares the SHA256, and then runs the updater. The update finishes when that result is a success.
- **A host created with `console-host.json`.** `deploy.py --execute --wait` builds the bundle, uploads it to the artifact bucket, updates the stack's `CodeKey` and `CodeSha256`, and then runs the updater on the host ([guide to deploying on existing infrastructure](DEPLOYMENT_en.md)). If you updated only the stack, run the following command as root in Run Command of SSM.

```bash
/opt/dbops-runtime/bin/python \
  /opt/dbops-unified/app/unified-console/host/updater.py
```

The update tool checks the host account and role and the existing code bucket, and then checks the SHA256 of the downloaded file and the internal manifest. When the checks finish, it stops the services and replaces the code. If host reconfiguration or the status check fails, it restores the previous code and leaves the command result as failed. If the SHA256 in the stack settings is the same as the value already applied, it does not change the code, and only when the settings changed does it create the host settings again and restart the services.

The central management workspace is kept as regular files in `/var/lib/dbops-unified/central-source` (files that the console saved stay as they are, and the rest are refreshed with the content of the new release — [Connection between central management and the installation wizard deployment](CENTRAL_BINDING_en.md)), and the installation job records, generated files, and installation configuration are also preserved. The list of investigation target services registered with "Service investigation" of AI stack deployment is in the state directory (`/var/lib/dbops-unified/modules/ai-deploy/app_services.json`), so it remains regardless of updates. The list in the release folder that an operator filled with services through the workstation procedure (`ai-agent/workflow/app_services.json`) is also moved to the new release (if it is the empty default, the file of the new release is used as it is). An installation job in progress is interrupted according to the service shutdown procedure. AWS operations that already ran are not undone by restoring the code. The previous code and failed versions remain in `/opt/dbops-unified/previous*` and `failed-*`, and the applied release is recorded in `/var/lib/dbops-unified/installed-release.json`.

## Publish a release for new installations

`quick-create.json` is published with the download address and SHA256 of the code bundle as default values. Build the common UI, and then run the commands from the repository root.

```bash
python3 unified-console/host/build-release.py --bucket <code publishing bucket> --download-origin https://<code CDN domain> --output /tmp/dbops-unified-releases
python3 unified-console/host/publish-release.py /tmp/dbops-unified-releases/<release ID> --profile <profile> --expected-account <account ID>
```

`build-release.py` does not call AWS. It builds the bundle, fills the `ArtifactUrl` and `ArtifactSha256` default values into the repository's `quick-create.json`, and places `unified-console.tgz`, `quick-create.json`, and `manifest.json` in `<output folder>/<release ID>/`. The release ID is a 20-character value made from the SHA256 of the bundle and the template content, so a change to the template alone also makes a new release. `--download-origin` must have the form `https://<name>.cloudfront.net` with no trailing `/`, and you specify the bucket Region with `--bucket-region` (default `ap-northeast-2`).

`publish-release.py` runs only when the profile has assumed a role whose role name is `Admin` and the account matches the account of `--expected-account`. It uploads the two files `unified-console.tgz` and `quick-create.json` under `unified-console-releases/<release ID>/` in the bucket, downloads the uploaded files again over anonymous HTTPS, and compares the SHA256. A published release is not overwritten. When publishing finishes, `published` in `manifest.json` becomes `true`, and the download address of the template (`template_download_url`) is printed.

The download button and the update values of the workshop guide (`unified-console/workshop`) come from this `manifest.json`. When you publish a new release, rebuild with `unified-console/workshop/build.py --release-manifest <release folder>/manifest.json` and publish with `publish.py`. The procedure is in the [workshop README](../workshop/README.md) (Korean).
