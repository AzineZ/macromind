#!/usr/bin/env bash

if [ "$#" -ge 2 ]; then
  count="${3:-5}"
  python -m scripts.run_pipeline "$1" "$2" --count "$count"
else
  echo "Project is ready."
  echo "To analyze a player, run:"
  echo "  ./start_project.sh \"GameName\" \"TagLine\" 5"
fi