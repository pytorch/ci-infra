# The actions-cache fetcher (scripts/python/fetcher.py): keeps shallow mirrors of the
# configured repos, publishes each new main archive to this cluster's bucket and serves
# the current state, with presigned GET URLs, to the runner pods' actions-cache-sync
# init container. Ingress: networkpolicy.yaml.
#
# A credential holder (the bucket's only writer), so it runs on the base nodes, never
# next to runner or job pods. One replica: its mirrors and archives are rebuilt from
# GitHub on start, and while no pod is Ready the init containers fail open to codeload.
#
# Placeholders (deploy.sh): __IMAGE__ __BUCKET__ __REGION__ __REPOS__
# __POLL_INTERVAL_SECONDS__ __RETENTION_HOURS__
apiVersion: apps/v1
kind: Deployment
metadata:
  name: actions-cache-fetcher
  namespace: actions-cache
  labels:
    osdc.io/module: actions-cache
    app.kubernetes.io/name: actions-cache-fetcher
spec:
  replicas: 1
  # Matches the startup probe's 15 minutes and deploy.sh's rollout wait: a first clone and
  # publish can outlast the 10-minute default and would fail the rollout early.
  progressDeadlineSeconds: 900
  # The new pod is Ready (its archives published) before the old one goes.
  strategy:
    type: RollingUpdate
    rollingUpdate:
      maxSurge: 1
      maxUnavailable: 0
  selector:
    matchLabels:
      app.kubernetes.io/name: actions-cache-fetcher
  template:
    metadata:
      labels:
        app.kubernetes.io/name: actions-cache-fetcher
        osdc.io/module: actions-cache
    spec:
      serviceAccountName: actions-cache-fetcher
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
        - name: fetcher
          # Content-hash tag pinned by digest (deploy.sh), so IfNotPresent is correct.
          image: __IMAGE__
          ports:
            - name: http
              containerPort: 8080
              protocol: TCP
          env:
            - name: PYTHONUNBUFFERED
              value: "1"
            - name: ACTIONS_CACHE_BUCKET
              value: "__BUCKET__"
            - name: AWS_REGION
              value: "__REGION__"
            - name: AWS_DEFAULT_REGION
              value: "__REGION__"
            - name: ACTIONS_CACHE_REPOS
              value: "__REPOS__"
            - name: POLL_INTERVAL_SECONDS
              value: "__POLL_INTERVAL_SECONDS__"
            - name: RETENTION_HOURS
              value: "__RETENTION_HOURS__"
            - name: DATA_DIR
              value: /data
            - name: PORT
              value: "8080"
          # The first clone of a large repo takes minutes, so liveness waits for the
          # startup probe instead of restarting the pod mid-clone.
          startupProbe:
            httpGet:
              path: /healthz
              port: http
            periodSeconds: 10
            timeoutSeconds: 5
            failureThreshold: 90
          livenessProbe:
            httpGet:
              path: /healthz
              port: http
            periodSeconds: 30
            timeoutSeconds: 10
            failureThreshold: 5
          readinessProbe:
            httpGet:
              path: /readyz
              port: http
            periodSeconds: 10
            timeoutSeconds: 5
            failureThreshold: 3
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
              cpu: 250m
              memory: 512Mi
            limits:
              cpu: "2"
              memory: 2Gi
          volumeMounts:
            - name: data
              mountPath: /data
            - name: tmp
              mountPath: /tmp
      volumes:
        # Git mirrors and archives being built; all rebuilt from GitHub on restart.
        - name: data
          emptyDir:
            sizeLimit: 10Gi
        - name: tmp
          emptyDir:
            sizeLimit: 1Gi

---
apiVersion: v1
kind: Service
metadata:
  name: actions-cache-fetcher
  namespace: actions-cache
  labels:
    osdc.io/module: actions-cache
    app.kubernetes.io/name: actions-cache-fetcher
spec:
  type: ClusterIP
  selector:
    app.kubernetes.io/name: actions-cache-fetcher
  ports:
    - name: http
      protocol: TCP
      port: 8080
      targetPort: http
