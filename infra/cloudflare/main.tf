# The records for the names one environment's reverse proxy serves: A records to the host's address in production, CNAMEs
# to the home server in dev/QA (see var.cname_targets). The names come from config/<environment>.env, which a test holds
# the cluster's addresses to, so DNS and the reverse proxy can't disagree about them. They are DNS-only: the
# firmware pins Let's Encrypt's roots, so nothing may sit in front of the servers and swap in another CA (see the
# firmware's README). Dev and production are applied separately (the Cloudflare workflow, by hand), each with its
# own state.
locals {
  settings = { for line in regexall("(?m)^([A-Z][A-Z0-9_]*)=(.*)$", file("${path.module}/../../config/${var.environment}.env")) : line[0] => trimspace(line[1]) }

  # Where the environment's names point: a CNAME target (dev/QA, on the home server) or, without one, an A record to the
  # environment's address.
  cname_target = lookup(var.cname_targets, var.environment, null)

  # APEX_HOST and www. redirect to APP_HOST (config/*.env), but all of them need a record. API_HOST is the screens' API,
  # and LEGACY_HOST the name the settings site and the API shared before (still the API for boards flashed then).
  # TAUTH_HOST is Tinyauth and ID_HOST Pocket ID, which every environment runs for itself.
  # DB_VIEWER_HOST is the database viewer, only where DB_VIEWER turns it on (dev/QA), and REDIS_VIEWER_HOST the Redis
  # viewer, only where REDIS_VIEWER does.
  # Plus any extra_names of the environment's (other sites on the same host).
  names = setunion(
    [
      local.settings.APEX_HOST, "www.${local.settings.APEX_HOST}", local.settings.APP_HOST, local.settings.API_HOST,
      local.settings.LEGACY_HOST, local.settings.LOGS_HOST, local.settings.METRICS_HOST, local.settings.TAUTH_HOST,
      local.settings.ID_HOST,
    ],
    local.settings.DB_VIEWER == "true" ? [local.settings.DB_VIEWER_HOST] : [],
    local.settings.REDIS_VIEWER == "true" ? [local.settings.REDIS_VIEWER_HOST] : [],
    lookup(var.extra_names, var.environment, []),
  )
}

resource "cloudflare_dns_record" "host" {
  for_each = local.names

  zone_id = var.zone_ids[var.environment]
  name    = each.value
  type    = local.cname_target == null ? "A" : "CNAME"
  content = local.cname_target == null ? var.host_ips[var.environment] : local.cname_target
  ttl     = 300
  proxied = false
  comment = "${var.environment} (managed by Terraform, infra/cloudflare)"
}
