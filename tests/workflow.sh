#!/usr/bin/env bash
set -eu
cd "$(dirname "$0")"
case ${1:-all} in
  all) exec python3 workflow.py ;;
  state|create|prepare|deliver) exec python3 workflow.py "Workflow.test_$1" ;;
  *) exit 2 ;;
esac
