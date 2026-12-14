#!/bin/bash
# Build the ingestion image and push it to the stack's ECR repository.
#
# The image is tagged `latest` (what the Fargate task runs) and `git-<commit>`,
# so `bun run refresh` can tell whether the pushed image matches the code.
#
# Requires Docker, AWS credentials (AWS_PROFILE or the default chain), and a
# deployed stack. AWS_REGION defaults to us-east-1, STACK_NAME to
# WisconsinBotGraphRAG.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "$SCRIPT_DIR/../../.." && pwd)"
REGION="${AWS_REGION:-us-east-1}"
STACK_NAME="${STACK_NAME:-WisconsinBotGraphRAG}"

ECR_URI=$(aws cloudformation describe-stacks \
  --stack-name "$STACK_NAME" \
  --region "$REGION" \
  --query "Stacks[0].Outputs[?OutputKey=='IngestionRepositoryUri'].OutputValue" \
  --output text)
if [[ -z "$ECR_URI" || "$ECR_URI" == "None" ]]; then
  echo "ERROR: stack $STACK_NAME in $REGION has no IngestionRepositoryUri output. Deploy it first."
  exit 1
fi

COMMIT=$(git -C "$REPO_ROOT" rev-parse HEAD)
if [[ -n "$(git -C "$REPO_ROOT" status --porcelain -- tools/ingestion ':!tools/ingestion/dev' ':!tools/ingestion/tests' ':!tools/ingestion/refresh.py')" ]]; then
  echo "ERROR: tools/ingestion has uncommitted changes. Commit them first, so the image"
  echo "       tag names the code it was built from."
  exit 1
fi

REGISTRY="${ECR_URI%%/*}"
echo "Repository: $ECR_URI"
echo "Commit:     $COMMIT"

aws ecr get-login-password --region "$REGION" | \
  docker login --username AWS --password-stdin "$REGISTRY"

docker build --platform linux/amd64 \
  --label "org.opencontainers.image.revision=$COMMIT" \
  -t "$ECR_URI:latest" -t "$ECR_URI:git-$COMMIT" \
  -f "$SCRIPT_DIR/Dockerfile" "$REPO_ROOT"

docker push "$ECR_URI:git-$COMMIT"
docker push "$ECR_URI:latest"

echo "Pushed $ECR_URI:latest (git-$COMMIT)"
