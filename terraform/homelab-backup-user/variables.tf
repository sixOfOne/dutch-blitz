variable "enable_aws" {
  description = "When true, create the IAM user and its policy. Keep false for a local validate that calls nothing."
  type        = bool
  default     = false
}

variable "aws_region" {
  description = "AWS region of the backup bucket."
  type        = string
  default     = "us-east-2"
}

variable "name_prefix" {
  description = "Name prefix for the IAM user."
  type        = string
  default     = "dutch-blitz"
}

variable "backup_bucket_name" {
  description = "Existing score-backup bucket (created by terraform/backup). Name stays in the gitignored tfvars."
  type        = string
  default     = ""
}

variable "backup_prefix" {
  description = "Prefix in the backup bucket this user may use. Separate from the game-night prefix dutch-blitz/."
  type        = string
  default     = "dutch-blitz/homelab"
}
