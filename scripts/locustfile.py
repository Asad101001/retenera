"""Locust load test suite for Retenera API (run with: locust -f scripts/locustfile.py)."""

from __future__ import annotations

from locust import HttpUser, between, task


class ReteneraUser(HttpUser):
    wait_time = between(0.5, 2.0)

    @task(4)
    def health(self) -> None:
        self.client.get("/health")

    @task(3)
    def summary(self) -> None:
        self.client.get("/summary")

    @task(2)
    def digest(self) -> None:
        self.client.get("/edge/digest")

    @task(2)
    def due_questions(self) -> None:
        self.client.get("/due")

    @task(1)
    def list_concepts(self) -> None:
        self.client.get("/concepts")
