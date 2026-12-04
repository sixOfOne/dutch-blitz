# IAM user for Dutch Blitz score backups from the homelab k3s cluster.
# Only the owner applies this root, and the owner creates the access key
# by hand. This root deliberately does NOT create an aws_iam_access_key:
# that resource would store the secret in Terraform state.
#
# Scope: the existing score-backup bucket (terraform/backup), prefix
# dutch-blitz/homelab/ only. It can list that prefix and read and write
# objects under it. It cannot delete objects, and it cannot touch the
# game-night prefix dutch-blitz/ or any other bucket.
#
# Apply (owner):
#   terraform -chdir=terraform/homelab-backup-user init -backend-config=../backend.hcl
#   terraform -chdir=terraform/homelab-backup-user plan  -var-file=../terraform.tfvars -var=enable_aws=true
#   terraform -chdir=terraform/homelab-backup-user apply -var-file=../terraform.tfvars -var=enable_aws=true
terraform {
  required_version = ">= 1.10.0"

  required_providers {
    aws = {
      source  = "hashicorp/aws"
      version = "~> 6.69"
    }
    null = {
      source  = "hashicorp/null"
      version = "~> 3.2"
    }
  }

  # Owner-only state, same bucket as the other roots, separate key.
  backend "s3" {
    key          = "dutch-blitz/homelab-backup-user/terraform.tfstate"
    use_lockfile = true
    encrypt      = true
  }
}

provider "aws" {
  region = var.aws_region

  access_key = var.enable_aws ? null : "local-only"
  secret_key = var.enable_aws ? null : "local-only"

  skip_credentials_validation = !var.enable_aws
  skip_requesting_account_id  = !var.enable_aws
  skip_metadata_api_check     = true
  skip_region_validation      = !var.enable_aws
}

resource "null_resource" "local_ready" {
  count = var.enable_aws ? 0 : 1

  triggers = {
    note = "AWS is off. The IAM user is not created."
  }
}

data "aws_s3_bucket" "backups" {
  count  = var.enable_aws ? 1 : 0
  bucket = var.backup_bucket_name
}

locals {
  prefix = trim(var.backup_prefix, "/")
}

data "aws_iam_policy_document" "homelab_backup" {
  count = var.enable_aws ? 1 : 0

  statement {
    sid       = "ListHomelabPrefixOnly"
    actions   = ["s3:ListBucket"]
    resources = [data.aws_s3_bucket.backups[0].arn]

    condition {
      test     = "StringLike"
      variable = "s3:prefix"
      values   = [local.prefix, "${local.prefix}/*"]
    }
  }

  statement {
    sid       = "ReadWriteHomelabSnapshots"
    actions   = ["s3:GetObject", "s3:PutObject"]
    resources = ["${data.aws_s3_bucket.backups[0].arn}/${local.prefix}/*"]
  }
}

resource "aws_iam_user" "homelab_backup" {
  count = var.enable_aws ? 1 : 0
  name  = "${var.name_prefix}-homelab-backup"
  path  = "/"

  tags = {
    Project = "dutch-blitz"
    Purpose = "homelab-k3s-score-backup"
  }
}

resource "aws_iam_user_policy" "homelab_backup" {
  count  = var.enable_aws ? 1 : 0
  name   = "${var.name_prefix}-homelab-backup"
  user   = aws_iam_user.homelab_backup[0].name
  policy = data.aws_iam_policy_document.homelab_backup[0].json
}
