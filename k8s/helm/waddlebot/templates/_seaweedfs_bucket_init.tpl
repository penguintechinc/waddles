{{/*
SeaweedFS bucket initialization (creates bucketName, "recordings", the bundle-executor bucket,
the platform-secret escrow bucket and -- bundled mode -- the bundle-storage bucket if absent,
sets default SSE bucket encryption, and enables escrow versioning). ONE definition, rendered as:

  * an initContainer on hub-api (templates/hub-api.yaml) -- the default. hub-api's platform
    vault refuses to boot without the escrow bucket (hub_api/services/platform_secrets/
    bootstrap.py `escrow_unavailable`), so the bucket MUST exist before hub-api's main
    container starts. It used to be a post-install/post-upgrade hook Job, which deadlocked
    every FRESH install under `helm upgrade --wait` (deploy-dal2alpha.yml): --wait never
    completes while hub-api crash-loops, and post hooks only run after --wait. The init
    container waits (bounded) for the S3 gateway, then creates idempotently (create-if-absent,
    success if present); on failure the kubelet retries it with backoff, so a fresh install
    converges with no manual steps. hub-api's runtime fail-closed check is unchanged.
  * a post-install/post-upgrade hook Job (templates/infrastructure/seaweedfs.yaml) ONLY when
    hub-api is disabled -- nothing then blocks `--wait` on the buckets.

amazon/aws-cli (Apache-2.0): SeaweedFS's S3 API is AWS-S3-compatible, no vendor client needed.
*/}}

{{/* Fail the render when the script budget does not leave margin under the Job deadline. */}}
{{- define "waddlebot.seaweedfsBucketInit.validate" -}}
{{- $bij := .Values.infrastructure.seaweedfs.bucketInitJob }}
{{- if gt (int $bij.totalBudgetSeconds) (sub (int $bij.activeDeadlineSeconds) 60) }}
{{- fail (printf "infrastructure.seaweedfs.bucketInitJob.totalBudgetSeconds (%d) must be <= activeDeadlineSeconds (%d) - 60" (int $bij.totalBudgetSeconds) (int $bij.activeDeadlineSeconds)) }}
{{- end }}
{{- end -}}

{{/* The bucket-init container spec (a single list item). Call with the root context. */}}
{{- define "waddlebot.seaweedfsBucketInit.container" -}}
{{- include "waddlebot.seaweedfsBucketInit.validate" . }}
{{- $bij := .Values.infrastructure.seaweedfs.bucketInitJob }}
- name: seaweedfs-bucket-init
  image: "{{ include "waddlebot.legacyModuleImage" (dict "root" . "module" "hub-api" "imageTag" .Values.hubApi.imageTag) }}"
  imagePullPolicy: {{ .Values.global.imagePullPolicy | default "IfNotPresent" }}
  securityContext:
    runAsNonRoot: true
    runAsUser: 1000
    runAsGroup: 1000
    allowPrivilegeEscalation: false
    readOnlyRootFilesystem: true
    seccompProfile:
      type: RuntimeDefault
    capabilities:
      drop: [ALL]
  command:
  - /usr/local/bin/python3
  - -c
  - |
    import json
    import os
    import sys
    import time
    import boto3
    from botocore.config import Config
    from botocore.exceptions import ClientError

    ENDPOINT = "{{ include "waddlebot.transitTls.s3Endpoint" . }}"
    CA_BUNDLE = "{{ include "waddlebot.transitTls.caPath" . }}"
    TOTAL_BUDGET = {{ int $bij.totalBudgetSeconds }}
    CALL_TIMEOUT = {{ int $bij.callTimeoutSeconds }}
    WAIT_MAX = {{ int $bij.waitMaxSeconds }}
    EXPECTED = {{ if eq .Values.bundleStorage.mode "bundled" }}5{{ else }}4{{ end }}
    BUCKETS = [
        "{{ .Values.infrastructure.seaweedfs.bucketName }}",
        "recordings",
        "{{ .Values.pipeline.rustDataPlane.bundleExecutor.bucketName }}",
        "{{ .Values.infrastructure.seaweedfs.escrow.bucketName }}",
    {{- if eq .Values.bundleStorage.mode "bundled" }}
        "{{ .Values.bundleStorage.bucketName }}",
    {{- end }}
    ]
    START_TS = time.monotonic()

    def elapsed() -> int:
        return int(time.monotonic() - START_TS)

    def remaining() -> int:
        return TOTAL_BUDGET - elapsed()

    def log(msg: str) -> None:
        ts = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        print(f"{ts} bucket-init: {msg}", flush=True)

    def budget_check(label: str) -> None:
        if remaining() <= 0:
            log(f"ERROR: total budget exhausted elapsed={elapsed()}s/budget={TOTAL_BUDGET}s while: {label}")
            sys.exit(1)

    def s3_client():
        to = max(1, min(CALL_TIMEOUT, remaining()))
        return boto3.client(
            "s3",
            endpoint_url=ENDPOINT,
            aws_access_key_id=os.environ["S3_ACCESS_KEY_ID"],
            aws_secret_access_key=os.environ["S3_SECRET_ACCESS_KEY"],
            region_name="us-east-1",
            verify=CA_BUNDLE,
            config=Config(
                connect_timeout=to,
                read_timeout=to,
                retries={"max_attempts": 1},
                s3={"addressing_style": "path"},
            ),
        )

    log(f"waiting for S3 endpoint {ENDPOINT} (max {WAIT_MAX}s, total budget {TOTAL_BUDGET}s)")
    wait_start = time.monotonic()
    attempt = 0
    while True:
        attempt += 1
        budget_check(f"waiting for S3 endpoint {ENDPOINT}")
        t0 = time.monotonic()
        try:
            s3_client().list_buckets()
            break
        except Exception as exc:
            took = int(time.monotonic() - t0)
            log(f"attempt {attempt} failed took={took}s: {exc}")
            waited = int(time.monotonic() - wait_start)
            if waited >= WAIT_MAX:
                log(f"ERROR: S3 endpoint {ENDPOINT} not ready after {waited}s/{WAIT_MAX}s attempts={attempt} elapsed={elapsed()}s/budget={TOTAL_BUDGET}s")
                sys.exit(1)
            time.sleep(3)

    waited = int(time.monotonic() - wait_start)
    log(f"S3 endpoint ready after {waited}s (elapsed={elapsed()}s/budget={TOTAL_BUDGET}s)")

    verified = 0
    for bucket in BUCKETS:
        budget_check(f"bucket {bucket}")
        log(f"bucket {bucket}: ensure exists (elapsed={elapsed()}s/budget={TOTAL_BUDGET}s)")
        client = s3_client()
        try:
            client.head_bucket(Bucket=bucket)
        except ClientError as exc:
            code = str(exc.response.get("Error", {}).get("Code", ""))
            if code in ("404", "NoSuchBucket", "NotFound"):
                try:
                    client.create_bucket(Bucket=bucket)
                except ClientError as ce:
                    ccode = str(ce.response.get("Error", {}).get("Code", ""))
                    if ccode not in ("BucketAlreadyOwnedByYou", "BucketAlreadyExists"):
                        raise
            else:
                raise
    {{- if and .Values.infrastructure.seaweedfs.encryption.enabled .Values.infrastructure.seaweedfs.encryption.autoEncryptBucket (or .Values.infrastructure.seaweedfs.encryption.secretName (include "waddlebot.kms.objectStorageActive" .)) }}
        log(f"bucket {bucket}: put_bucket_encryption")
        client.put_bucket_encryption(
            Bucket=bucket,
            ServerSideEncryptionConfiguration=json.loads('{{ include "waddlebot.kms.bucketEncryptionConfig" . }}'),
        )
    {{- end }}
        client.head_bucket(Bucket=bucket)
        verified += 1
        log(f"bucket {bucket}: verified ({verified}/{EXPECTED})")

    {{- if .Values.infrastructure.seaweedfs.escrow.versioning }}
    log("bucket {{ .Values.infrastructure.seaweedfs.escrow.bucketName }}: put_bucket_versioning")
    try:
        s3_client().put_bucket_versioning(
            Bucket="{{ .Values.infrastructure.seaweedfs.escrow.bucketName }}",
            VersioningConfiguration={"Status": "Enabled"},
        )
    except Exception as exc:
        print(
            f"WARNING: could not enable versioning on {{ .Values.infrastructure.seaweedfs.escrow.bucketName }} -- escrow history is NOT retained: {exc}",
            file=sys.stderr,
            flush=True,
        )
    {{- end }}

    s3_client().list_buckets()
    if EXPECTED < 1 or verified != EXPECTED:
        log(f"ERROR: {verified}/{EXPECTED} buckets verified")
        sys.exit(1)
    log(f"{verified}/{EXPECTED} buckets verified (elapsed={elapsed()}s/budget={TOTAL_BUDGET}s)")
  env:
  # Dedicated "bucket-init" identity (Admin) -- never the shared rootUser/rootPassword admin
  # credential. Exposed ONLY to this run-to-completion container's env (env is per-container:
  # the long-running hub-api container never sees it). See values.yaml
  # infrastructure.seaweedfs.identities.bucketInit.
  - name: S3_ACCESS_KEY_ID
    valueFrom:
      secretKeyRef:
        name: waddlebot-secrets
        key: BUCKET_INIT_S3_ACCESS_KEY_ID
  - name: S3_SECRET_ACCESS_KEY
    valueFrom:
      secretKeyRef:
        name: waddlebot-secrets
        key: BUCKET_INIT_S3_SECRET_ACCESS_KEY
  resources:
    {{- toYaml $bij.resources | nindent 4 }}
  volumeMounts:
  {{- include "waddlebot.transitTls.caVolumeMount" . | nindent 2 }}
{{- end -}}
