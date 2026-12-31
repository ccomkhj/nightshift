# Set up a shared EKS cluster

An admin follows these steps once. After that, members join with one file and need no API key.

> **This kit has not been run on EKS yet.** The namespace, its limits, and the cleanup are tested on Docker
> Desktop. The node pool, the storage class, the network policy, and the Bedrock role have never been tried
> together on a real EKS cluster. Do step 6 before you invite anyone, and please report what breaks.

You need a cluster with [Karpenter](https://karpenter.sh/docs/getting-started/) 1.0 or newer and the
[EBS CSI driver](https://docs.aws.amazon.com/eks/latest/userguide/ebs-csi.html), and `kubectl`, `aws`, and admin
rights for it. The files do not fit EKS Auto Mode, which has node and storage classes of its own. Replace
`my-cluster` in every command. Run the commands in a clone of this repository.

## 1. Create the namespace

Edit the group and the numbers in [`kubernetes-namespace.yaml`](../kubernetes-namespace.yaml), then apply it:

```bash
kubectl --context my-cluster apply -f docs/kubernetes-namespace.yaml
```

Put the members into that group. This maps an IAM role that they use to the group `nightshift-users`:

```bash
aws eks create-access-entry --cluster-name my-cluster --principal-arn <MEMBER_ROLE_ARN> \
  --type STANDARD --kubernetes-groups nightshift-users
```

Optional: [`kubernetes-cleanup.yaml`](../kubernetes-cleanup.yaml) deletes every shift 14 days after it ended.
**It also deletes results that nobody pulled.** Without it, finished shifts keep their volumes, and use up the quota,
until somebody runs `nightshift rm`. Edit `KEEP_DAYS`, then apply it:

```bash
kubectl --context my-cluster apply -f docs/kubernetes-cleanup.yaml
```

## 2. Enforce the network policy

The namespace has a NetworkPolicy, but on EKS nothing enforces it until you
[turn that on in the VPC CNI add-on](https://docs.aws.amazon.com/eks/latest/userguide/cni-network-policy-configure.html).

**This activates every NetworkPolicy that is already in the cluster**, also those of other teams that never had an
effect. List them first, and make sure that each one is right:

```bash
kubectl --context my-cluster get networkpolicy -A
```

See what the add-on has now:

```bash
aws eks describe-addon --cluster-name my-cluster --addon-name vpc-cni \
  --query 'addon.[addonVersion,serviceAccountRoleArn,configurationValues]'
```

The first value is the version. AWS asks for 1.21 or newer. If there are configuration values, add them to the JSON
below. If there is a role, add `--service-account-role-arn` with that role. Then turn enforcement on:

```bash
aws eks update-addon --cluster-name my-cluster --addon-name vpc-cni --resolve-conflicts PRESERVE \
  --configuration-values '{"enableNetworkPolicy": "true"}'
kubectl --context my-cluster -n kube-system rollout status daemonset/aws-node
```

Prove it. This pod has the label of a sandbox, and tries the API server at its private address, then a public one:

```bash
cat > check.py <<'EOF'
import os, socket, time
time.sleep(10)   # a new pod may send anything until the plugin has set up its policy
for host in os.environ["KUBERNETES_SERVICE_HOST"], "aws.amazon.com":
    try:
        socket.create_connection((host, 443), 5).close()
        print(host, "reachable")
    except OSError as err:
        print(host, "blocked:", err)
EOF
kubectl --context my-cluster -n nightshift run policy-check --rm -i --restart=Never --image=python:3.12-slim \
  --labels=app.kubernetes.io/name=nightshift --command -- python3 -c "$(cat check.py)"
```

The private address must be `blocked` and `aws.amazon.com` must be `reachable`. Run it again with the name
`control-check` and without `--labels`: now both must be `reachable`, or the first result proves nothing. Keep these
two names. The plugin treats pods as one if their names are equal
[up to the last hyphen](https://docs.aws.amazon.com/eks/latest/userguide/cni-network-policy.html).

## 3. Create the Bedrock role

Follow [Give the shift access to AWS](../how-to-use.md#give-the-shift-access-to-aws) up to the service account, with
two differences:

- Call the role and the service account `nightshift-bedrock` instead of `nightshift-aws`, also in `trust.json`.
- Use the [policy that Claude Code needs](https://code.claude.com/docs/en/amazon-bedrock#iam-configuration): invoke
  models (`bedrock:InvokeModel`, `bedrock:InvokeModelWithResponseStream`), look up inference profiles
  (`bedrock:ListInferenceProfiles`, `bedrock:GetInferenceProfile`), and subscribe to a model through Bedrock (two
  `aws-marketplace` actions). Members spend on your account, so allow only the
  models you want to pay for.

An AWS account must also submit Anthropic's use case form once. The same page shows how.

## 4. Add the nodes and the storage class

Edit `nodeClassRef` and the limits in [`nodepool.yaml`](nodepool.yaml). Check that your node class keeps pods away
from the IAM role of the node. This must print the two values that `nodepool.yaml` names:

```bash
kubectl --context my-cluster get ec2nodeclass my-node-class -o jsonpath='{.spec.metadataOptions}{"\n"}'
```

With them, set `node.hostNetwork` to `true` in the configuration of the
[EBS CSI add-on](https://docs.aws.amazon.com/eks/latest/userguide/ebs-csi.html). Otherwise the driver cannot see how
many volumes fit on a node. Then apply both files:

```bash
kubectl --context my-cluster apply -f docs/eks/nodepool.yaml -f docs/eks/storageclass.yaml
kubectl --context my-cluster get nodepool nightshift     # READY must be True
```

An EBS volume never leaves its zone. When a spot node is lost, Karpenter reads the zone of the shift's volume and
starts the replacement there. That works only if the subnets of the node class cover that zone.

## 5. Give members the profile

Edit [`team.json`](team.json): the context name, the region, and the default size of a shift. It must hold no
secrets.

Claude Code chooses the model, and its choice changes over time. To
[pin it](https://code.claude.com/docs/en/amazon-bedrock#4-pin-model-versions), add variables such as
`ANTHROPIC_DEFAULT_OPUS_MODEL` to `env`. The same page says which models need an account that lets Bedrock retain data.

Put the file where members can get it, such as an internal repository. A member needs
[nightshift](../how-to-use.md#1-set-up-once), `kubectl`, and `aws` with the role from step 1, which must allow
`eks:DescribeCluster`. Then three commands are enough:

```bash
aws eks update-kubeconfig --name my-cluster --alias my-cluster     # the alias is the context in team.json
nightshift cluster join team.json
nightshift run "Fix the failing tests" --done-when "make test" --on team
```

## 6. Test it

Join the cluster yourself first, as in step 5.

**Bedrock and scale from zero.** The first command must show no nodes:

```bash
kubectl --context my-cluster get nodes -l dedicated=nightshift
nightshift demo --agent claude --on team
nightshift logs -f
```

Expect `waiting for a node` for a few minutes, then a shift that ends with `succeeded`, which proves that the role
works. The node goes away about 5 minutes after its last pod ended. Reading a report or pulling a branch starts a
small pod that lives for up to 15 minutes.

**A spot interruption.** Karpenter reacts to the two-minute warning only if its
[interruption queue](https://karpenter.sh/docs/concepts/disruption/#interruption) is set up. Start a shift that takes
20 minutes and needs no Claude:

```bash
nightshift run "Count to ten" --no-repo --agent-cmd 'sleep 120; echo x >> count.txt' \
  --done-when 'test $(wc -l < count.txt) -ge 10' --on team
```

When `nightshift status` shows its second session, look up the node, the instance, and the zone:

```bash
kubectl --context my-cluster -n nightshift get pods -l nightshift.role=shift -o wide
kubectl --context my-cluster get nodes -l dedicated=nightshift \
  -o 'custom-columns=NODE:.metadata.name,INSTANCE:.spec.providerID,TYPE:.metadata.labels.karpenter\.sh/capacity-type,ZONE:.metadata.labels.topology\.kubernetes\.io/zone'
```

In the EC2 console, open **Spot Requests**, select the request of that instance, and choose **Actions**,
[**Initiate interruption**](https://docs.aws.amazon.com/AWSEC2/latest/UserGuide/initiate-a-spot-instance-interruption.html).
The instance is gone two minutes later. Run the two `kubectl` commands and `nightshift status` again. Expect:

- a new node in the same zone, with a new pod of the same shift
- a shift that is `starting` until that pod runs, and then continues with the next session
- a line in `nightshift logs` that says that the sandbox was interrupted or restarted
- `succeeded` in the end

If the pod stays pending, `nightshift status` says why. `volume node affinity conflict` means that no node can start
in the zone of the volume. Add a subnet of that zone to the node class.
