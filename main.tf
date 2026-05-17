provider "aws" {
  region  = "us-east-1"
  profile = "boogeycloud"
}

# --- Variables ---
variable "alert_email" {
  description = "The email address that will receive the availability alerts"
  type        = string
  default     = "ali.annus02@gmail.com"
}

variable "steam_target_urls" {
  description = "Steam pages to poll for Steam Machine availability"
  type        = list(string)
  default = [
    "https://store.steampowered.com/hardware/steammachine",
    "https://store.steampowered.com/sale/steammachine?curator_clanid=45479024"
  ]
}

variable "alert_suppression_minutes" {
  description = "Suppress repeated alerts for this many minutes after a notification"
  type        = number
  default     = 30
}

# --- SNS Topic & Subscription ---
resource "aws_sns_topic" "steam_alert_topic" {
  name = "aws-steam-machine-alert-topic"
}

resource "aws_sns_topic_subscription" "email_target" {
  topic_arn = aws_sns_topic.steam_alert_topic.arn
  protocol  = "email"
  endpoint  = var.alert_email
}

# --- IAM Role & Policies ---
resource "aws_iam_role" "lambda_exec_role" {
  name = "aws_steam_machine_alert_role"

  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Action    = "sts:AssumeRole"
      Effect    = "Allow"
      Principal = { Service = "lambda.amazonaws.com" }
    }]
  })
}

resource "aws_iam_role_policy_attachment" "lambda_basic_execution" {
  role       = aws_iam_role.lambda_exec_role.name
  policy_arn = "arn:aws:iam::aws:policy/service-role/AWSLambdaBasicExecutionRole"
}

resource "aws_iam_policy" "sns_publish_policy" {
  name = "aws_steam_machine_sns_publish"
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect   = "Allow"
      Action   = "sns:Publish"
      Resource = aws_sns_topic.steam_alert_topic.arn
    }]
  })
}

resource "aws_dynamodb_table" "alert_state" {
  name         = "aws-steam-machine-alert-state"
  billing_mode = "PAY_PER_REQUEST"
  hash_key     = "monitor_id"

  attribute {
    name = "monitor_id"
    type = "S"
  }
}

resource "aws_iam_policy" "dynamodb_state_policy" {
  name = "aws_steam_machine_ddb_state"
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect = "Allow"
      Action = [
        "dynamodb:GetItem",
        "dynamodb:PutItem",
        "dynamodb:UpdateItem"
      ]
      Resource = aws_dynamodb_table.alert_state.arn
    }]
  })
}

resource "aws_iam_role_policy_attachment" "lambda_sns_attach" {
  role       = aws_iam_role.lambda_exec_role.name
  policy_arn = aws_iam_policy.sns_publish_policy.arn
}

resource "aws_iam_role_policy_attachment" "lambda_dynamodb_attach" {
  role       = aws_iam_role.lambda_exec_role.name
  policy_arn = aws_iam_policy.dynamodb_state_policy.arn
}

# --- Lambda Function ---
# Automatically zips the python file for deployment
data "archive_file" "lambda_zip" {
  type        = "zip"
  source_file = "lambda_function.py"
  output_path = "lambda_function.zip"
}

resource "aws_lambda_function" "steam_scraper" {
  filename         = data.archive_file.lambda_zip.output_path
  source_code_hash = data.archive_file.lambda_zip.output_base64sha256
  function_name    = "aws-steam-machine-alert-fn"
  role             = aws_iam_role.lambda_exec_role.arn
  handler          = "lambda_function.lambda_handler"
  runtime          = "python3.12"
  timeout          = 20
  memory_size      = 128

  environment {
    variables = {
      SNS_TOPIC_ARN             = aws_sns_topic.steam_alert_topic.arn
      TARGET_URLS               = jsonencode(var.steam_target_urls)
      ALERT_STATE_TABLE         = aws_dynamodb_table.alert_state.name
      ALERT_SUPPRESSION_MINUTES = tostring(var.alert_suppression_minutes)
    }
  }
}

# --- EventBridge Scheduler (Runs every 5 minutes) ---
resource "aws_cloudwatch_event_rule" "five_min_cron" {
  name                = "aws-steam-machine-alert-cron"
  schedule_expression = "rate(5 minutes)"
}

resource "aws_cloudwatch_event_target" "trigger_lambda" {
  rule      = aws_cloudwatch_event_rule.five_min_cron.name
  target_id = "TriggerSteamScraper"
  arn       = aws_lambda_function.steam_scraper.arn
}

resource "aws_lambda_permission" "allow_eventbridge" {
  statement_id  = "AllowExecutionFromCloudWatch"
  action        = "lambda:InvokeFunction"
  function_name = aws_lambda_function.steam_scraper.function_name
  principal     = "events.amazonaws.com"
  source_arn    = aws_cloudwatch_event_rule.five_min_cron.arn
}