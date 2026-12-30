# Applied by deploy.sh only with two replicas or more: with one, minAvailable 1 would block every
# node drain.
apiVersion: policy/v1
kind: PodDisruptionBudget
metadata:
  name: git-object-cache
  namespace: git-object-cache
  labels:
    osdc.io/module: git-object-cache
spec:
  minAvailable: 1
  selector:
    matchLabels:
      app.kubernetes.io/name: git-object-cache
