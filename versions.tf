terraform {
  # 1.9 for validations that look at more than one variable.
  required_version = ">= 1.9"

  required_providers {
    aws = {
      source  = "hashicorp/aws"
      version = ">= 6.21" # the first release that accepts python3.14
    }

    archive = {
      source  = "hashicorp/archive"
      version = ">= 2.4"
    }
  }
}
