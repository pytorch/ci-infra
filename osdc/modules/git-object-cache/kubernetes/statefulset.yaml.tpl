# The Git object cache servers. Each replica keeps its own data on its own volume and serves
# clients on its own Service (replica-service.yaml.tpl). Who may connect: networkpolicy.yaml.
#
# On the base nodes, never next to runner or job pods. Spreading over zones and nodes is a
# preference, so a cluster with a single base node can still run every replica.
#
# Placeholders (deploy.sh): __IMAGE__ __REPLICAS__ __PVC_SIZE__ __CONFIG_SHA256__
# __CPU_REQUEST__ __MEMORY_REQUEST__ __CPU_LIMIT__ __MEMORY_LIMIT__
apiVersion: apps/v1
kind: StatefulSet
metadata:
  name: git-object-cache
  namespace: git-object-cache
  labels:
    osdc.io/module: git-object-cache
    app.kubernetes.io/name: git-object-cache
spec:
  replicas: __REPLICAS__
  serviceName: git-object-cache-headless
  podManagementPolicy: Parallel
  updateStrategy:
    type: RollingUpdate
  selector:
    matchLabels:
      app.kubernetes.io/name: git-object-cache
  template:
    metadata:
      labels:
        osdc.io/module: git-object-cache
        app.kubernetes.io/name: git-object-cache
      annotations:
        # Rolls the pods when service.json changes. The server reloads a new certificate by
        # itself, so the TLS Secret has no such annotation.
        osdc.io/config-sha256: "__CONFIG_SHA256__"
    spec:
      serviceAccountName: git-object-cache
      automountServiceAccountToken: true
      # Otherwise the Services git-a, git-b.. put GIT_* variables into the environment.
      enableServiceLinks: false
      # The pause container is then PID 1 and reaps the git processes an interrupted transfer
      # orphans. The server would leave them as zombies until the pod runs out of PIDs.
      shareProcessNamespace: true
      # goc_server.py drains client requests for up to 25 s, then ends its fills and threads.
      terminationGracePeriodSeconds: 45
      nodeSelector:
        role: base-infrastructure
      tolerations:
        - key: CriticalAddonsOnly
          operator: Exists
          effect: NoSchedule
      topologySpreadConstraints:
        - maxSkew: 1
          topologyKey: topology.kubernetes.io/zone
          whenUnsatisfiable: ScheduleAnyway
          labelSelector:
            matchLabels:
              app.kubernetes.io/name: git-object-cache
      affinity:
        podAntiAffinity:
          preferredDuringSchedulingIgnoredDuringExecution:
            - weight: 100
              podAffinityTerm:
                topologyKey: kubernetes.io/hostname
                labelSelector:
                  matchLabels:
                    app.kubernetes.io/name: git-object-cache
      securityContext:
        runAsNonRoot: true
        runAsUser: 1000
        runAsGroup: 1000
        fsGroup: 1000
        # A recursive chown of the volume at every start would take minutes.
        fsGroupChangePolicy: OnRootMismatch
        seccompProfile:
          type: RuntimeDefault
      containers:
        - name: server
          # Content-hash tag pinned by digest (deploy.sh), so IfNotPresent is correct.
          image: __IMAGE__
          imagePullPolicy: IfNotPresent
          ports:
            - name: https
              containerPort: 8443
              protocol: TCP
            - name: peer
              containerPort: 8444
              protocol: TCP
            - name: ops
              containerPort: 9090
              protocol: TCP
          env:
            - name: PYTHONUNBUFFERED
              value: "1"
            - name: POD_NAME
              valueFrom:
                fieldRef:
                  fieldPath: metadata.name
            - name: GOC_DATA_DIR
              value: /data
          # Checking the volume's stores at start can take minutes, so liveness waits for it.
          startupProbe:
            httpGet:
              path: /healthz
              port: ops
            periodSeconds: 5
            timeoutSeconds: 5
            failureThreshold: 120
          livenessProbe:
            httpGet:
              path: /healthz
              port: ops
            periodSeconds: 30
            timeoutSeconds: 10
            failureThreshold: 5
          readinessProbe:
            httpGet:
              path: /readyz
              port: ops
            periodSeconds: 5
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
              cpu: "__CPU_REQUEST__"
              memory: __MEMORY_REQUEST__
            limits:
              cpu: "__CPU_LIMIT__"
              memory: __MEMORY_LIMIT__
          volumeMounts:
            - name: data
              mountPath: /data
            - name: tmp
              mountPath: /tmp
            - name: config
              mountPath: /etc/git-object-cache
              readOnly: true
            - name: tls
              mountPath: /etc/tls
              readOnly: true
            - name: peer
              mountPath: /etc/peer
              readOnly: true
      volumes:
        # Request bodies are spooled here, twice at most: 64 requests of 16 MiB each.
        - name: tmp
          emptyDir:
            sizeLimit: 4Gi
        - name: config
          configMap:
            name: git-object-cache-config
        - name: tls
          secret:
            secretName: git-object-cache-tls
            defaultMode: 0440
        - name: peer
          secret:
            secretName: git-object-cache-peer
            defaultMode: 0440
  volumeClaimTemplates:
    - metadata:
        name: data
        labels:
          osdc.io/module: git-object-cache
          app.kubernetes.io/name: git-object-cache
      spec:
        accessModes:
          - ReadWriteOnce
        storageClassName: gp3
        resources:
          requests:
            storage: __PVC_SIZE__

---
apiVersion: v1
kind: Service
metadata:
  name: git-object-cache-headless
  namespace: git-object-cache
  labels:
    osdc.io/module: git-object-cache
    app.kubernetes.io/name: git-object-cache
spec:
  type: ClusterIP
  clusterIP: None
  selector:
    app.kubernetes.io/name: git-object-cache
  ports:
    - name: peer
      protocol: TCP
      port: 8444
      targetPort: peer

---
apiVersion: v1
kind: Service
metadata:
  name: git-object-cache-metrics
  namespace: git-object-cache
  labels:
    osdc.io/module: git-object-cache
    app.kubernetes.io/name: git-object-cache
    app.kubernetes.io/component: metrics
spec:
  type: ClusterIP
  selector:
    app.kubernetes.io/name: git-object-cache
  ports:
    - name: ops
      protocol: TCP
      port: 9090
      targetPort: ops
