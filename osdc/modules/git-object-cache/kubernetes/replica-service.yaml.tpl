# One replica's own address: clients pick a replica by name, so each has a Service of its own.
# 443 is what clients use, 8444 what the other replicas use.
#
# The app.kubernetes.io/name selector looks redundant next to the pod name but is not: the VPC
# CNI opens this ClusterIP to the peers' egress rule only when the Service selector carries the
# labels that rule names.
#
# Placeholders (deploy.sh): __REPLICA_NAME__ __POD_NAME__
apiVersion: v1
kind: Service
metadata:
  name: __REPLICA_NAME__
  namespace: git-object-cache
  labels:
    osdc.io/module: git-object-cache
    app.kubernetes.io/name: git-object-cache
    app.kubernetes.io/component: replica
spec:
  type: ClusterIP
  selector:
    app.kubernetes.io/name: git-object-cache
    statefulset.kubernetes.io/pod-name: __POD_NAME__
  ports:
    - name: https
      protocol: TCP
      port: 443
      targetPort: https
    - name: peer
      protocol: TCP
      port: 8444
      targetPort: peer
