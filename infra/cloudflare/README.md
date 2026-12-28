# Cloudflare DNS

The records for the names each environment's reverse proxy serves (`APEX_HOST`, `www.`, `APP_HOST`, `API_HOST`,
`LEGACY_HOST`, `TAUTH_HOST`, `ID_HOST`, `LOGS_HOST`, `METRICS_HOST`, `DB_VIEWER_HOST` where `DB_VIEWER=true` and `REDIS_VIEWER_HOST` where `REDIS_VIEWER=true`, in
`config/<environment>.env`), each in its own zone
(`zone_ids` in `variables.tf`): dev in `countdown.build`, production in `countdown.run`. Production's are A records to its
host. Dev/QA runs on the home server, so its are CNAMEs to `home.vorkinn.org` (`cname_targets` in `variables.tf`;
the cluster's cloudflare-ddns keeps `*.vorkinn.org` on the home's address). Every environment runs its own Tinyauth and
Pocket ID, so `TAUTH_HOST` and `ID_HOST` get records in both. Keep Countdown's names out of `vorkinn.org`:
a record there overrides the zone's wildcard and takes the name from whatever else uses it. They are DNS-only, so nothing sits in front of the servers: the firmware pins Let's Encrypt's roots.

The zone's other records (Resend's `send`, `rsend` and `resend._domainkey`) are not managed here.

## Changing DNS

Edit `host_ips` or `cname_targets` in `variables.tf` (for example, to move production to a new host), or the hostnames in
`config/<environment>.env`, in a pull request. The workflow (`.github/workflows/cloudflare.yml`) comments the plan of
both environments on the PR: a table of each record it creates, changes or destroys (type, name and content, before and
after), with the full plan folded below it as a coloured diff (`plan-summary.sh` writes it). The same table is the run's
summary, which is what you see when you approve an apply, and a plan that destroys or replaces a record also puts a
warning at the top of the run. Every push to main checks and plans both environments too (whatever it changed), which
shows any drift in the run's summary. Nothing is applied when the PR merges, and releases and promotions leave DNS alone. Each
environment is applied on its own, with its own state (`cloudflare/terraform.tfstate` for dev,
`cloudflare/prod/terraform.tfstate` for prod): run **Cloudflare** from the Actions tab on `main`, pick the environment and
tick *apply*. It plans first, and asks for approval (in `terraform` for dev, `terraform-prod` for production) only if the
plan changes something; it applies exactly that plan. Without *apply* it only plans, on any ref, which shows drift. A
failed apply is retried the same way.

To cut a name over to another host: merge the change, apply dev's DNS and production's as each is needed, and deploy
the release that serves the new name. If a cutover changes a name or an address, Traefik may ask for its certificate
before the record exists and wait a while to retry, so restart it (`kubectl -n traefik rollout restart deploy/traefik`)
once the apply is done.

## Setup

State lives in an Oracle Cloud Object Storage bucket, through its S3-compatible API (`backend.tf`), under the keys
`cloudflare/terraform.tfstate` (dev) and `cloudflare/prod/terraform.tfstate` (production). One-time setup in Oracle Cloud:
create a private bucket with versioning on, a customer secret key (Profile > User settings > Customer secret keys) for a
user that may manage objects in it, and note the Object Storage namespace and the bucket's region. Then add the variables
`TF_STATE_BUCKET`, `TF_STATE_REGION` (e.g. `eu-frankfurt-1`) and `TF_STATE_ENDPOINT`
(`https://<namespace>.compat.objectstorage.<region>.oraclecloud.com`) in the repo's Settings > Secrets and variables >
Actions. The workflow sets `AWS_REQUEST_CHECKSUM_CALCULATION` and `AWS_RESPONSE_CHECKSUM_VALIDATION` to `when_required`,
which Oracle's S3 API needs (export both to run Terraform from your own machine). State locking is off, so the workflow's
concurrency group keeps applies to one at a time.

**The credentials are in OpenBao, not GitHub** (`secrets-map.json` lists them; the shared action
`nvorkinn/.github/actions/openbao-secrets` logs in with the job's GitHub OIDC token and reads them into the job's
environment). Each job logs in as a role of cloud-stack's `openbao/roles.json`, which decides what it can read:

- **plan** logs in as `countdown-server-terraform-plan`, bound to this repository alone, as plans run on any pull
  request with no environment: `infra/cloudflare/read`, a **Zone:DNS:Read** token, which a plan uses as
  `CLOUDFLARE_API_TOKEN`, and the state bucket's key at `countdown/terraform-state`. Fork pull requests get
  no OIDC token, so they have no plan;
- **apply** logs in as `countdown-server-terraform` or `countdown-server-terraform-prod`, bound to the `terraform` or
  `terraform-prod` environment, whose OIDC token a job only gets once the environment's reviewers have approved:
  `infra/cloudflare/edit`, a **Zone:DNS:Edit** token, which apply uses as `CLOUDFLARE_API_TOKEN`, and the same state key.

So the write token is readable only from the reviewer-gated `terraform` and `terraform-prod` environments (and by
home-stack's deploy). One Edit token serves both environments' zones.

Cloudflare has no OIDC federation for its API, so these are API tokens. Make them **account-owned** (Manage Account >
Account API tokens, which keep working if you leave the organisation), with the single permission **Zone > DNS** (Read or
Edit) and **Zone Resources** covering all zones in the account (so both `countdown.build` and `countdown.run`); set an expiry if you will rotate them. To rotate
one, write the new token to its path in OpenBao.
