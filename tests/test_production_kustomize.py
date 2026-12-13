import subprocess
import unittest
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]


def _render(rel_path: str) -> list[dict]:
    out = subprocess.check_output(
        ["kubectl", "kustomize", str(ROOT / rel_path)],
        text=True,
    )
    return [doc for doc in yaml.safe_load_all(out) if doc]


class ProductionKustomizeTest(unittest.TestCase):
    def test_production_platform_renders_secrets_sa_and_network_policies(self):
        docs = _render("environments/production/platform")
        by_kind_name = {(d["kind"], d["metadata"]["name"]): d for d in docs}
        self.assertIn(("ServiceAccount", "legal-app"), by_kind_name)
        self.assertIn(("ClusterSecretStore", "legal-prod-aws"), by_kind_name)
        for sec in (
            "legal-database",
            "legal-redis",
            "legal-auth-secret",
            "legal-llm-secret",
            "legal-litellm-secret",
            "legal-google-secret",
            "legal-smtp-secret",
        ):
            self.assertIn(("ExternalSecret", sec), by_kind_name)
        worker_pol = by_kind_name[("NetworkPolicy", "worker")]
        worker_ports = {
            p["port"]
            for rule in worker_pol["spec"]["egress"]
            for p in rule.get("ports", [])
        }
        self.assertTrue({443, 587, 465}.issubset(worker_ports))
        for pol in (
            "default-deny",
            "frontend",
            "backend",
            "worker",
            "scheduler",
            "litellm-proxy",
            "migration",
        ):
            self.assertIn(("NetworkPolicy", pol), by_kind_name)

    def test_production_apps_render_stage_b_c_contracts(self):
        docs = _render("environments/production/apps")
        by_kind_name = {(d["kind"], d["metadata"]["name"]): d for d in docs}

        # Core production resources present
        for key in (
            ("Deployment", "legal-backend"),
            ("Deployment", "legal-frontend"),
            ("Deployment", "legal-worker"),
            ("Deployment", "legal-scheduler"),
            ("Deployment", "legal-litellm-proxy"),
            ("Service", "legal-litellm-proxy"),
            ("PodDisruptionBudget", "legal-backend"),
            ("PodDisruptionBudget", "legal-frontend"),
            ("PodDisruptionBudget", "legal-worker"),
            ("PodDisruptionBudget", "legal-litellm-proxy"),
            ("HorizontalPodAutoscaler", "legal-backend"),
            ("HorizontalPodAutoscaler", "legal-frontend"),
            ("HorizontalPodAutoscaler", "legal-litellm-proxy"),
            ("TriggerAuthentication", "legal-redis-auth"),
            ("ScaledObject", "legal-worker-scaler"),
            ("Ingress", "legal-checker"),
            ("Job", "legal-db-migrate"),
        ):
            self.assertIn(key, by_kind_name)

        # ConfigMap carries Stage A production settings
        cfg = next(
            d["data"]
            for d in docs
            if d["kind"] == "ConfigMap" and d["metadata"]["name"].startswith("legal-backend-config")
        )
        self.assertEqual(cfg["APP_ENV"], "production")
        self.assertEqual(cfg["AUTH_MODE"], "on")
        self.assertEqual(cfg["STORAGE_BACKEND"], "s3")
        self.assertEqual(cfg["RATE_LIMIT_ENABLED"], "on")
        self.assertEqual(cfg["ASSESSMENT_QUEUE"], "celery")
        self.assertEqual(cfg["ASSESSMENT_LLM"], "openai")
        self.assertEqual(cfg["OPENAI_BASE_URL"], "http://legal-litellm-proxy:4000/v1")

        # Backend, worker, scheduler use Pod Identity SA, emptyDir scratch (no PVC / gemini-keys), and /ready
        backend = by_kind_name[("Deployment", "legal-backend")]
        b_spec = backend["spec"]["template"]["spec"]
        self.assertEqual(b_spec["serviceAccountName"], "legal-app")
        self.assertTrue(b_spec["automountServiceAccountToken"])
        b_container = b_spec["containers"][0]
        self.assertEqual(b_container["readinessProbe"]["httpGet"]["path"], "/ready")
        self.assertEqual({m["name"] for m in b_container["volumeMounts"]}, {"cache", "tmp"})
        b_vols = {v["name"]: v for v in b_spec["volumes"]}
        self.assertIn("emptyDir", b_vols["cache"])
        self.assertNotIn("gemini-keys", b_vols)
        b_envs = {e["name"]: e for e in b_container["env"]}
        self.assertEqual(b_envs["AUTH_SECRET"]["valueFrom"]["secretKeyRef"]["name"], "legal-auth-secret")
        self.assertEqual(b_envs["OPENAI_API_KEY"]["valueFrom"]["secretKeyRef"]["name"], "legal-litellm-secret")

        worker = by_kind_name[("Deployment", "legal-worker")]
        w_spec = worker["spec"]["template"]["spec"]
        self.assertEqual(w_spec["serviceAccountName"], "legal-app")
        w_container = w_spec["containers"][0]
        self.assertEqual({m["name"] for m in w_container["volumeMounts"]}, {"cache", "tmp"})
        self.assertNotIn("gemini-keys", {v["name"] for v in w_spec["volumes"]})

        # Dedicated single-replica Celery Beat scheduler
        scheduler = by_kind_name[("Deployment", "legal-scheduler")]
        self.assertEqual(scheduler["spec"]["replicas"], 1)
        self.assertEqual(scheduler["spec"]["strategy"]["type"], "Recreate")
        self.assertEqual(
            {m["name"] for m in scheduler["spec"]["template"]["spec"]["containers"][0]["volumeMounts"]},
            {"cache", "tmp"},
        )

        # ALB HTTPS Ingress & PreSync hook
        ingress = by_kind_name[("Ingress", "legal-checker")]
        self.assertEqual(ingress["spec"]["ingressClassName"], "alb")
        self.assertEqual(ingress["metadata"]["annotations"]["alb.ingress.kubernetes.io/healthcheck-path"], "/ready")

        job = by_kind_name[("Job", "legal-db-migrate")]
        self.assertEqual(job["metadata"]["annotations"]["argocd.argoproj.io/hook"], "PreSync")

    def test_local_platform_and_apps_keep_production_parity(self):
        plat_docs = _render("environments/local/platform")
        plat_by_key = {(d["kind"], d["metadata"]["name"]): d for d in plat_docs}
        for sec in ("legal-database", "legal-redis", "legal-llm-secret", "legal-auth-secret", "legal-s3-local-secret"):
            self.assertIn(("ExternalSecret", sec), plat_by_key)
        self.assertIn(("NetworkPolicy", "migration"), plat_by_key)
        for role in ("backend", "worker"):
            egress = plat_by_key[("NetworkPolicy", role)]["spec"]["egress"]
            ports = {p["port"] for rule in egress for p in rule.get("ports", [])}
            self.assertIn(4566, ports)
        mig_ports = {
            p["port"]
            for rule in plat_by_key[("NetworkPolicy", "migration")]["spec"]["egress"]
            for p in rule.get("ports", [])
        }
        self.assertIn(5432, mig_ports)

        apps_docs = _render("environments/local/apps")
        apps_by_key = {(d["kind"], d["metadata"]["name"]): d for d in apps_docs}
        cfg = next(
            d["data"]
            for d in apps_docs
            if d["kind"] == "ConfigMap" and d["metadata"]["name"].startswith("legal-backend-config")
        )
        self.assertEqual(cfg["STORAGE_BACKEND"], "s3")
        self.assertEqual(cfg["S3_BUCKET"], "legal-checker-local-documents")
        self.assertEqual(cfg["DB_POOL_ENABLED"], "on")
        self.assertEqual(cfg["RATE_LIMIT_ENABLED"], "on")
        backend = apps_by_key[("Deployment", "legal-backend")]
        self.assertEqual(
            backend["spec"]["template"]["spec"]["containers"][0]["readinessProbe"]["httpGet"]["path"],
            "/ready",
        )


if __name__ == "__main__":
    unittest.main()
