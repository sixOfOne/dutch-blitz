output "iam_user_name" {
  description = "IAM user the owner creates an access key for."
  value       = var.enable_aws ? aws_iam_user.homelab_backup[0].name : null
}

output "allowed_prefix" {
  description = "Only objects under this prefix can be read or written."
  value       = "${trim(var.backup_prefix, "/")}/"
}
