# Egress to the Kubernetes API, for the servers and the certificate rotator alike. Pods reach it
# through the `kubernetes` Service, whose address (__K8S_API_CIDR__, set by deploy.sh) no
# selector can name.
apiVersion: networking.k8s.io/v1
kind: NetworkPolicy
metadata:
  name: kubernetes-api-egress
  namespace: git-object-cache
  labels:
    osdc.io/module: git-object-cache
spec:
  podSelector: {}
  policyTypes:
    - Egress
  egress:
    - to:
        - ipBlock:
            cidr: "__K8S_API_CIDR__"
      ports:
        - protocol: TCP
          port: 443
