# Interactive checkout fixture

This is a CPU-only, linux/amd64 handoff for infrastructure review. The mock provider serves four fixed Responses events on pod loopback and checks that the next request contains the Cargo E0308 diagnostic. No account, network exception, Secret, ConfigMap, exec/attach permission, provider subscription or GPU is required.

Review the exact [rendered example](review-job.json) and [file and image digests](provenance.json). The example UUID is for review. Render a fresh operation before admission:

```sh
python runner/checkout-fixture/render.py "$operation" > job.json
```

Stage the exact CLI and control OCI layouts under the names and manifest digests in `images.json` in the node runtime. The checker uses the pinned official Rust image in `render.py`. All containers use `imagePullPolicy: Never`. The localhost references are intended as names in the node image store. They do not require a registry service. This branch supplies two OCI layouts privately and source publicly. Any image import, admission allowlist change or cluster execution is a separate operator action.

Within `arc`, a tokenless Job seeds the fixed Rust files, starts the two native sidecars, and runs the CLI as a regular init container. Once that writer exits the collector reads the bounded workspace read-only. The CLI cannot mount the control plane, evaluator or checker scratch. At maximum overlap the declared aggregate is 2 CPUs and 1 GiB. The 180-second Job has no retries and retains terminal logs for up to one hour. Empty directories carry the workspace, IPC, isolated CLI home and compiler scratch. For admission review, restrict the new images to these fixed container roles and commands. An image allowlist alone would also accept other commands in the Rust image. The fixed helper offers at most two offline locked Cargo checks. No general shell tool is exposed.

**Trusted accounting.** A fixed supervisor launches Codex directly, consumes child output through a private pipe and emits one structured report. It records monotonic worker wall time, deltas from cgroup v2 CPU usage and throttled time, and lifetime cgroup memory peak when visible. It also records wait4 process user/system CPU and maximum RSS (Linux KiB). These count the supervised CLI and its waited children according to kernel semantics; they exclude the checker, issuer and collector. Maximum RSS does not equal total memory charged to the cgroup. Node/Prometheus metrics remain separate and may be absent. Missing counters stay null. The fixture issuer has its own named log; mock usage is never written to a live token ledger.

A scoped dispatcher with the captured Job UID can read evidence before cleanup via:

```sh
python runner/checkout-fixture/collect.py "$operation" "$job_uid" "$private_evidence_directory"
```

This read-only command checks the dispatcher identity and the Job/Pod spec, validates the kubelet exit and pod UID, and saves resource evidence under `resources/` even when the candidate or usage cannot pass. A successful collection records the mock receipt, an independent exact-source verdict (by candidate digest) and the collector binding. Conflicting replays fail. Collect before deletion or TTL expiry.

**Offline reproduction.** On the prepared rootless host, `build OUTPUT_DIRECTORY` constructs private layout copies from the existing cached build layers and pinned binaries. Rebuilds need verification against the reviewed output digests; do not substitute a new digest. `verify_layout.py OUTPUT_DIRECTORY` hashes every referenced blob, checks the file roster of the scratch CLI and control overlay, and compares both to the reviewed digests. `rehearse.py OUTPUT_DIRECTORY` executes the exact rendered commands with bounded rootless containers and no uplink, then uses the same evidence collector with synthetic kubelet metadata. The Podman keeper only emulates a Kubernetes emptyDir's lifetime between containers. This does not test k3s admission, Kubernetes native sidecar support, cluster cgroup visibility or live provider access.

The worker needs its own 16 MiB emptyDir at /tmp for CLI startup. The checker uses a separate temporary volume. Rootless rehearsals disable Podman's automatically writable temporary filesystems on the worker to match the rendered read-only root. The optional offline controls for rehearse.py are no-worker-tmp and no-checker. Only normal mode produces a candidate.

The supervisor reports an allowlisted exit stage and stderr category, a temporary-file creation check, checker socket presence and loopback issuer reachability. It discards all stderr text after classification, including unrecognized messages. The dispatcher retains the diagnostic with the stopped worker's identity and resource counters before attempting candidate collection. A failed worker carries unknown provider usage. A missing sidecar at startup can prevent worker launch altogether. Kubernetes cannot produce a supervisor diagnostic when the supervisor itself never starts.

### Cached-image startup probe

Render a one-shot synthetic diagnostic without contacting a cluster:

```sh
python3 runner/checkout-fixture/startup_probe.py "$(cat /proc/sys/kernel/random/uuid)" > startup-job.json
```

The renderer retains the original cached CLI, checker and control images, worker CLI arguments, init order, private /tmp, UID, mounts, sandbox and resource caps. The pinned checker compiles a fixed static stderr classifier offline and verifies its binary digest before opening its readiness socket. The worker executes the classifier from its existing read-only IPC mount. Its child is /bin/codex; child stdout is reduced to startup checkpoints. On failure this dedicated synthetic probe also reports the exit code and up to 768 printable bytes of actual stderr. Only use it with the rendered credential-free loopback fixture. The normal supervisor retains its category-only policy. The loopback peer returns one scripted final message and records only whether that request occurred. There is no edit, grade or usage receipt. With no diagnostic JSON, check the named role's startup or termination state. An unclassified result does not identify the cause.

For offline controls, pass startup-probe or startup-probe-no-tmp to rehearse.py with the original cached OCI artifact directory.

### Restricted k3s Rust edit fixture

Render the synthetic Job with `python3 runner/checkout-fixture/scoped_job.py UUID`. Use the existing exact-template admission and scoped dispatcher. After termination, `collect.py UUID JOB_UID PRIVATE_EVIDENCE_DIR --scoped` verifies the stopped worker, build, tree, mock receipt and measurements.

The credential-free CLI sees the checkout read-only. Its registered editor accepts two no-argument transitions, each with an exact preimage. The editor opens only the seeded file mounted at a fixed path. A separate Cargo service returns E0308 on the broken source. Following repair, a separate Rust container compiles and executes the candidate and the pinned collector checks the entire tree. The mock and editor share a fixture container. This is appropriate for known synthetic inputs only.

The rootless protected app-server rehearsal remains available in `runner/split-fixture`. A production controller should resolve applicable project instructions from the pinned checkout in their directory order, give them to the protected model-side session, and bind file operations to separately authenticated, authorized execution. That binding and private artifact transport still require production validation. The synthetic empty-project instruction setting belongs only to this fixture.
