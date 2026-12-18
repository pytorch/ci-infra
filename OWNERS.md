# Component owners: ci-infra

This page lists the components of the PyTorch CI infrastructure that have code in pytorch/ci-infra, what each one does and who owns it. Owners review changes to their paths: [CODEOWNERS](CODEOWNERS) requests their review automatically.

The full map of components across all the CI repos is on the PyTorch wiki: [CI infra components and owners](https://github.com/pytorch/pytorch/wiki/CI-infra-components-and-owners).

| Component | What it does | Where in this repo | Owners |
|---|---|---|---|
| Observability and alerting | Dashboards, alert rules, alert routing and health checks for the CI fleet. | Grafana, OSDC alert rules | Jean Schmidt (@jeanschmidt), Jathu Satkunarajah (@jathu), Andrey Talman (@atalman) |
| Cost monitoring | Cost data, cost dashboards and cost analysis for CI runners and Claude usage. | Claude billing dashboard | George Hong (@georgehong), Huy Do (@huydhn), Jathu Satkunarajah (@jathu) |
| EC2 Linux runners (ALI) | The older runner fleet, Linux side: Lambda functions start Amazon Linux EC2 instances when jobs queue. | `ali/` deploy | Jean Schmidt (@jeanschmidt), Huy Do (@huydhn), Thanh Ha (@zxiiro), Mick Tarsel (@mtarsel) |
| EC2 Windows runners (ALI) | The older runner fleet, Windows side: the same Lambda functions start Windows Server 2019 instances from an AMI built in test-infra. | `ali/` deploy, AMI pin | Andrey Talman (@atalman), Jean Schmidt (@jeanschmidt), Huy Do (@huydhn), Thanh Ha (@zxiiro), Mick Tarsel (@mtarsel) |
| macOS pet runners | Long-lived macOS runners (pet runners) on EC2 dedicated hosts, rotated daily. | Grafana dashboard | Jean Schmidt (@jeanschmidt), Huy Do (@huydhn), Nikita Shulga (@malfet, if he has access) * |
| OSDC (Kubernetes runners on EKS) | The newer runner fleet: ARC (Actions Runner Controller) runners on Amazon EKS clusters. | `osdc/`, 22 modules | Jean Schmidt (@jeanschmidt), Huy Do (@huydhn), Thanh Ha (@zxiiro), Mick Tarsel (@mtarsel) |
| Agent sandbox (in OSDC) | Runs untrusted AI agents in OSDC without giving them credentials: one gVisor-isolated pod per task, on its own node fleet. Jobs on OSDC runners call it over the network. | `osdc/modules/agent-sandbox/` | Huy Do (@huydhn), Ivan Zaitsev (@izaitsevfb) |
| Multi-tenant B200 hosts | Ansible setup for shared bare-metal hosts with NVIDIA B200 GPUs, plus the GPU runner image. | `multi-tenant/` (Ansible) | Wei Wang (@nWEIdia) *, Huy Do (@huydhn), Andrey Talman (@atalman) |
| GPU dev servers (gpu-dev) | Developers reserve 1, 2, 4 or 8 GPUs on a Kubernetes pod with SSH access. | `gpu-dev/` | Huy Do (@huydhn), Jathu Satkunarajah (@jathu) |
| CRCR (Cross-Repo CI Relay) | Forwards pytorch/pytorch PR events to downstream repos so they run their own CI, and triages vLLM CI failures on PyTorch nightly builds. | `crcr/` Terraform | Andrey Talman (@atalman), Alban Desmaison (@albanD), Jean Schmidt (@jeanschmidt). Also requested for review on `crcr/`, `.github/workflows/crcr-*.yml`: @fffrog, @can-gaa-hou |
| Claude GHA | GitHub Actions workflows that run Claude Code when a maintainer mentions @claude in an issue or comment. | `claude-code.yml` caller | Ivan Zaitsev (@izaitsevfb), Huy Do (@huydhn), Driss Guessous (@drisspg) * |

\* No write access to this repo yet, so CODEOWNERS leaves them out and GitHub does not request their review.

The EBS janitor (`ebs-janitor/`), which deletes disk volumes that old EC2 runners left behind, is owned by Huy Do (@huydhn) and Jean Schmidt (@jeanschmidt).

`argocd/`, an ArgoCD example left over from the legacy ARC setup and no longer deployed, is owned by Thanh Ha (@zxiiro) and Mick Tarsel (@mtarsel).

Paths that belong to no component above, such as the README, LICENSE and repo-wide config, are owned by Huy Do (@huydhn), Jean Schmidt (@jeanschmidt) and Thanh Ha (@zxiiro). The catch-all line at the top of CODEOWNERS sets this.

To change an owner, update CODEOWNERS and this page in the same PR.
