# Domain provenance (not exported to contestants)

- [Cloudflare's July 2, 2019 outage](https://blog.cloudflare.com/details-of-the-cloudflare-outage-on-july-2-2019/):
  a WAF rule bypassed the staged software rollout process and exhausted CPU globally.
  Disabling the affected rules restored traffic; Cloudflare committed to staging those changes.
- [Argo Rollouts canary releases](https://argo-rollouts.readthedocs.io/en/stable/features/canary/)
  separates incremental traffic weights, pauses, and analysis gates. Its
  [getting-started guide](https://argo-rollouts.readthedocs.io/en/stable/getting-started/)
  illustrates aborting a rollout and restoring the stable replica set.
- [Istio traffic shifting](https://istio.io/latest/docs/tasks/traffic-management/traffic-shifting/)
  illustrates changing real routing weights separately from deploying replicas. An
  incorrect late weight can affect live traffic even when the local rollout looks finished.
- [Kubernetes API resource versions](https://kubernetes.io/docs/reference/using-api/api-concepts/#resource-versions)
  documents conflict detection for concurrent updates. The task pairs that concern with
  an authoritative state read after an ambiguous reply; fixture revisions and idempotency
  keys are its own wire contract, not the Kubernetes or Istio API.

The fixture isolates the release controller and traffic management boundary without
requiring a working Kubernetes cluster or internet access.
