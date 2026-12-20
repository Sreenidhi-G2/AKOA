"""The only code that changes the cluster, and it can only do one thing: set a Deployment's replica count.

KubernetesScaler uses the Deployment `scale` subresource, so the permission it needs is just
get/patch on deployments/scale (see k8s/akoa-api-rbac.yaml). The `kubernetes` package is imported only
when a live scaler is actually used, so dry-run mode and the tests don't need it installed.
"""
import asyncio
from typing import Protocol

TIMEOUT = 10  # seconds per Kubernetes API call


class ScaleError(Exception):
    """A short, user-safe description of what went wrong (never a stack trace or API response body)."""


class Scaler(Protocol):
    async def current_replicas(self, name: str) -> int: ...
    async def scale(self, name: str, replicas: int) -> None: ...
    async def is_settled(self, name: str, replicas: int) -> bool: ...


class KubernetesScaler:
    def __init__(self, namespace: str, api=None):
        self.namespace = namespace
        self._api = api  # an AppsV1Api-like object; tests pass a fake

    def _apps(self):
        if self._api is None:
            try:
                from kubernetes import client, config
            except ImportError:
                raise ScaleError("The 'kubernetes' package is not installed (pip install kubernetes).") from None
            try:
                try:
                    config.load_incluster_config()
                except config.ConfigException:
                    config.load_kube_config()
            except Exception:  # noqa: BLE001
                raise ScaleError("Could not load Kubernetes credentials (no in-cluster config or kubeconfig).") from None
            self._api = client.AppsV1Api()
        return self._api

    async def _call(self, fn: str, *args, **kw):
        api = self._apps()

        def run():
            return getattr(api, fn)(*args, _request_timeout=TIMEOUT, **kw)

        try:
            return await asyncio.to_thread(run)
        except ScaleError:
            raise
        except Exception as e:  # noqa: BLE001
            status = getattr(e, "status", None)
            reason = getattr(e, "reason", None) or type(e).__name__
            if status == 404:
                raise ScaleError("Deployment not found in the configured namespace.") from None
            if status == 403:
                raise ScaleError("Kubernetes denied the request (AKOA's account may lack permission to scale deployments).") from None
            raise ScaleError(f"Kubernetes request failed: {status or ''} {reason}".strip()) from None

    async def current_replicas(self, name: str) -> int:
        s = await self._call("read_namespaced_deployment_scale", name, self.namespace)
        return int(s.spec.replicas or 0)

    async def scale(self, name: str, replicas: int) -> None:
        await self._call("patch_namespaced_deployment_scale", name, self.namespace, {"spec": {"replicas": int(replicas)}})

    async def is_settled(self, name: str, replicas: int) -> bool:
        d = await self._call("read_namespaced_deployment", name, self.namespace)
        st = d.status
        return (
            int(d.spec.replicas or 0) == replicas
            and int(st.replicas or 0) == replicas
            and int(st.ready_replicas or 0) == replicas
        )


def build_scaler(mode: str, namespace: str) -> Scaler | None:
    """None in dry-run mode: nothing in the pipeline can reach the cluster."""
    return KubernetesScaler(namespace) if mode == "live" else None
