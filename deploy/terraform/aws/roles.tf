data "aws_iam_openid_connect_provider" "eks" {
  url = var.oidc_issuer
}

locals {
  issuer       = trimprefix(var.oidc_issuer, "https://")
  registry     = "_config/active.json"
  lock         = "_checkpoints/_collector/*/*.lock"
  rules        = "rules/org=*/repo=*"
  review_files = ["${local.rules}/rules.json", "${local.rules}/rules.md", "${local.rules}/reviews/*.md"]
  approval     = "${local.rules}/approval.sha256"
  asks         = "${local.rules}/asks/*.json"
  # Workers may publish candidates but cannot write approval hashes.
  access = {
    portal = {
      read   = concat(local.review_files, [local.approval, local.lock, "_runs/*", "_index/archive/org=*/repo=*/count.json"])
      write  = ["${local.rules}/rules.json", local.approval, local.lock, local.registry]
      delete = [local.lock]
    }
    worker = {
      read   = [local.registry, "prs/*", "_index/*", "_checkpoints/*", "${local.rules}/state.json", local.asks]
      write  = concat(local.review_files, ["${local.rules}/state.json", local.asks, "prs/*", "kb/*", "_checkpoints/*", "_runs/*", "_index/*"])
      delete = [local.lock, "_checkpoints/_collector.lock"]
    }
    mcp = {
      read   = concat(local.review_files, [local.registry, local.approval, "prs/*", "_index/archive/org=*/repo=*/*.json"])
      write  = []
      delete = []
    }
  }
  managed = {
    worker = concat(
      [for kb in aws_bedrockagent_knowledge_base.history : {
        Effect   = "Allow"
        Action   = ["bedrock:StartIngestionJob", "bedrock:GetIngestionJob"]
        Resource = kb.arn
      }],
      var.enable_bedrock ? [{
        Effect    = "Allow"
        Action    = "cloudwatch:PutMetricData"
        Resource  = "*"
        Condition = { StringEquals = { "cloudwatch:namespace" = "PRCollector" } }
      }] : []
    )
    mcp = [for kb in aws_bedrockagent_knowledge_base.history : {
      Effect   = "Allow"
      Action   = "bedrock:Retrieve"
      Resource = kb.arn
    }]
    portal = []
  }
}

resource "aws_iam_role" "workload" {
  for_each = local.access
  name     = "${var.release}-${each.key}"
  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect    = "Allow"
      Principal = { Federated = data.aws_iam_openid_connect_provider.eks.arn }
      Action    = "sts:AssumeRoleWithWebIdentity"
      Condition = {
        StringEquals = {
          "${local.issuer}:sub" = "system:serviceaccount:${var.namespace}:${var.release}-${each.key}"
          "${local.issuer}:aud" = "sts.amazonaws.com"
        }
      }
    }]
  })
}

resource "aws_iam_role_policy" "workload" {
  for_each = local.access
  role     = aws_iam_role.workload[each.key].id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = concat(
      # GetObject on missing keys needs ListBucket to distinguish 404 from 403.
      [{ Effect = "Allow", Action = "s3:ListBucket", Resource = aws_s3_bucket.history.arn }],
      [for action, keys in {
        "s3:GetObject"    = each.value.read
        "s3:PutObject"    = each.value.write
        "s3:DeleteObject" = each.value.delete
        } : {
        Effect   = "Allow"
        Action   = action
        Resource = [for key in keys : "${aws_s3_bucket.history.arn}/${key}"]
      } if length(keys) > 0],
      local.managed[each.key]
    )
  })
}

output "helm_values" {
  value = yamlencode(merge({
    storage = { provider = "s3", bucket = aws_s3_bucket.history.bucket, region = var.region }
    serviceAccounts = { for name, role in aws_iam_role.workload : name => {
      annotations = { "eks.amazonaws.com/role-arn" = role.arn }
    } }
    env = merge(var.enable_bedrock ? {
      SPEND_LIMIT_USD    = tostring(var.embedding_limit_usd)
      INGESTION_PROVIDER = "bedrock"
      VECTOR_PROVIDER    = "bedrock"
      KB_ID              = aws_bedrockagent_knowledge_base.history[0].id
      KB_DATA_SOURCE_ID  = aws_bedrockagent_data_source.history[0].data_source_id
    } : {}, var.operations_email == null ? {} : { MINER_METRICS = "true" })
    },
    length(local.endpoint_values) == 0 ? {} : { endpoints = local.endpoint_values },
    { for role in ["portal", "mcp"] : role => merge(
      role == "portal" && var.portal_endpoint != null ? { origin = "https://${var.portal_endpoint.host}" } : {},
      contains(keys(local.sync_values), role) ? { existingSecret = "${var.release}-${role}" } : {}
    ) if(role == "portal" && var.portal_endpoint != null) || contains(keys(local.sync_values), role) },
    { for role in aws_iam_role.sync : "awsSecretStore" => {
      region         = var.region
      serviceAccount = var.credential_sync.service_account
      roleArn        = role.arn
    } },
    { for role in aws_iam_role.sync : "externalSecrets" => local.sync_values },
    length(local.credentials.worker) > 0 ? { existingSecret = "${var.release}-worker" } : {},
    { for role in ["worker"] : "secretKeys" => sort(tolist(local.credentials.worker)) if length(local.credentials.worker) > 0 }
  ))
}
