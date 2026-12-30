# Issues and renews the servers' certificate and publishes the public config.json and ca.pem
# client pods mount (scripts/python/goc_pki.py). deploy.sh also starts a Job from this CronJob
# and waits for it, so the certificates exist before the servers start.
#
# Placeholder (deploy.sh): __IMAGE__
apiVersion: batch/v1
kind: CronJob
metadata:
  name: git-object-cache-cert-rotator
  namespace: git-object-cache
  labels:
    osdc.io/module: git-object-cache
    app.kubernetes.io/name: git-object-cache-cert-rotator
  annotations:
    ignore-check.kube-linter.io/no-readiness-probe: "a batch container's readiness is its exit status"
spec:
  schedule: "23 */6 * * *"
  concurrencyPolicy: Forbid
  startingDeadlineSeconds: 3600
  successfulJobsHistoryLimit: 1
  failedJobsHistoryLimit: 3
  jobTemplate:
    metadata:
      labels:
        osdc.io/module: git-object-cache
        app.kubernetes.io/name: git-object-cache-cert-rotator
    spec:
      backoffLimit: 3
      activeDeadlineSeconds: 300
      template:
        metadata:
          labels:
            osdc.io/module: git-object-cache
            app.kubernetes.io/name: git-object-cache-cert-rotator
        spec:
          restartPolicy: Never
          serviceAccountName: git-object-cache-cert-rotator
          automountServiceAccountToken: true
          enableServiceLinks: false
          # It holds the CA key, so it never runs next to runner or job pods.
          nodeSelector:
            role: base-infrastructure
          tolerations:
            - key: CriticalAddonsOnly
              operator: Exists
              effect: NoSchedule
          securityContext:
            runAsNonRoot: true
            runAsUser: 1000
            runAsGroup: 1000
            fsGroup: 1000
            seccompProfile:
              type: RuntimeDefault
          containers:
            - name: rotator
              image: __IMAGE__
              imagePullPolicy: IfNotPresent
              command:
                - python3
                - /app/goc_pki.py
                - reconcile
                - --service-config
                - /etc/git-object-cache/service.json
              env:
                - name: PYTHONUNBUFFERED
                  value: "1"
              securityContext:
                allowPrivilegeEscalation: false
                readOnlyRootFilesystem: true
                runAsNonRoot: true
                runAsUser: 1000
                runAsGroup: 1000
                capabilities:
                  drop:
                    - ALL
                seccompProfile:
                  type: RuntimeDefault
              resources:
                requests:
                  cpu: 50m
                  memory: 64Mi
                limits:
                  cpu: 500m
                  memory: 256Mi
              volumeMounts:
                - name: config
                  mountPath: /etc/git-object-cache
                  readOnly: true
          volumes:
            - name: config
              configMap:
                name: git-object-cache-config
