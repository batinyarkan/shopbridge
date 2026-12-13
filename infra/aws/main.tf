# Reference AWS Production Microservice Topology for Shopbridge
# Deploys into Private VPC Subnets behind ALB/WAF with EventBridge + SQS FIFO + RDS Multi-AZ.

terraform {
  required_version = ">= 1.6.0"
  required_providers {
    aws = {
      source  = "hashicorp/aws"
      version = "~> 5.60"
    }
  }
}

variable "environment" {
  type    = string
  default = "production"
}

variable "vpc_private_subnet_ids" {
  type        = list(string)
  description = "Zero-public-IP private subnets for ECS Fargate tasks and RDS."
}

# 1. Commerce Migration Event Bus & Ordered FIFO Queue + Dead-Letter Queue
resource "aws_cloudwatch_event_bus" "commerce_migration" {
  name = "shopbridge-migration-${var.environment}"
}

resource "aws_sqs_queue" "orders_dlq" {
  name                        = "shopbridge-orders-dlq-${var.environment}.fifo"
  fifo_queue                  = true
  content_based_deduplication = true
  message_retention_seconds   = 1209600 # 14 days for controlled replay window
  kms_master_key_id           = "alias/aws/sqs"
}

resource "aws_sqs_queue" "orders_ingress" {
  name                        = "shopbridge-orders-ingress-${var.environment}.fifo"
  fifo_queue                  = true
  content_based_deduplication = false # Explicit SHA-256 Idempotency-Key deduplication
  visibility_timeout_seconds  = 60
  kms_master_key_id           = "alias/aws/sqs"

  redrive_policy = jsonencode({
    deadLetterTargetArn = aws_sqs_queue.orders_dlq.arn
    maxReceiveCount     = 5
  })
}

# 2. Vendor & JWT Credentials in AWS Secrets Manager (never exposed to AI agents)
resource "aws_secretsmanager_secret" "vendor_credentials" {
  name        = "shopbridge/${var.environment}/vendor-oauth-credentials"
  description = "Shopify Plus Admin GraphQL token, Legacy SFCC OAuth client secret, and JWT signing key"
}

# 3. ECS Fargate Cluster (Private Subnets Only)
resource "aws_ecs_cluster" "shopbridge" {
  name = "shopbridge-cluster-${var.environment}"

  setting {
    name  = "containerInsights"
    value = "enabled"
  }
}
