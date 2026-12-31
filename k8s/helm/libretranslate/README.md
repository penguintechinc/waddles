# libretranslate

Self-hosted in-cluster LibreTranslate instance (`v1.11.0`, multi-arch `amd64`/`arm64`) used by Waddles `translate-service` to compare against `GoogleTrans` when paid Google Cloud Translation is not chosen, and to supply baseline candidates to opt-in `TranslateGemma`.

## Security Baseline

- **Rootless & Immutable Rootfs**: `runAsNonRoot: true`, UID/GID `1000`, `capabilities.drop: [ALL]`, `seccompProfile: RuntimeDefault`, `readOnlyRootFilesystem: true`, `emptyDir` `/tmp`, PVC mounted at `/home/libretranslate/.local` (`# STATEFUL EXCEPTION (approved)`).
- **Zero-Trust L7 NetworkPolicy (`CiliumNetworkPolicy`)**: Default-deny namespace policy + explicit ingress on port `5000` ONLY from `waddlebot` pods labeled `waddles.penguintech.io/libretranslate-client: "true"`, limited to `GET /languages`, `POST /translate`, and `POST /detect`.
- **Tetragon `TracingPolicyNamespaced`**: `Sigkill` enforcement on `sys_execve` and `sys_execveat` allowing only the LibreTranslate venv Python binaries (plus `runc` init exemption).
