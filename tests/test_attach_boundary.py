"""Model the single upstream resource rule, not an API server or live RBAC."""
import unittest


class AttachRule(unittest.TestCase):
    @staticmethod
    def matches(namespace="arc", verb="create", resource="pods", subresource="attach",
                name="fixture-pod", **connection):
        # Namespace selects the RoleBinding. Kubernetes v1.31.4 RuleAllows
        # evaluates verb, group, combined resource and name. Connection options
        # and UID are deliberately absent from that authorization interface.
        return (namespace,verb,resource,subresource,name)==("arc","create","pods","attach","fixture-pod")

    def test_exact_name_and_subresource(self):
        self.assertTrue(self.matches())
        for change in (dict(namespace="other"),dict(name="other-pod"),dict(verb="get"),
                       dict(subresource="exec",command="shell"),dict(subresource="log"),
                       dict(resource="secrets",subresource="")):
            self.assertFalse(self.matches(**change))

    def test_uid_and_stream_constraints_are_outside_rbac(self):
        for options in (dict(uid="original",container="worker",tty=False),
                        dict(uid="replacement",container="worker",tty=False),
                        dict(uid="original",container="another-container",tty=True,stdin=True),
                        dict(uid="original",stdin_bytes=b"unregistered fixture action")):
            self.assertTrue(self.matches(**options))
