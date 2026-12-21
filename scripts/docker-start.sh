#!/bin/bash

docker run --rm \
  --name agent-portfolio \-p 8000:8000 \
  -e AGENT_API_KEY="${AGENT_API_KEY}" \
  -e AWS_REGION=us-east-1 \
  -e AWS_DEFAULT_REGION=us-east-1 \
  -e AWS_ACCESS_KEY_ID="${AGENT_AWS_ACCESS_KEY_ID}" \
  -e AWS_SECRET_ACCESS_KEY="${AGENT_AWS_SECRET_ACCESS_KEY}" \
  agent
