---
target_repo: example-org/widget
work_type: implementation
---
# Preserve file order in the manifest

List files in the order in which the user added them. When the user removes
and then adds a file again, put it at the end. Existing manifests must still
load. Verify the order after saving and reloading a manifest.
