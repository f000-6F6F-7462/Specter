"""Reconciles cameras between the remote cloud backend and the local Specter engine."""

import asyncio
import logging
from typing import Any

import httpx

logger = logging.getLogger(__name__)


class CameraSyncReconciler:
    """Synchronizes camera configurations from the cloud backend to the local Specter API."""

    def __init__(
        self,
        specter_api_url: str,
        owner_id: str,
        api_token: str,
        http_client: httpx.AsyncClient | None = None,
        local_owner_id: str | None = None,
    ) -> None:
        """Initializes the camera reconciler with connection parameters."""
        self._specter_api_url = specter_api_url.rstrip("/")
        self._owner_id = owner_id
        self._local_owner_id = local_owner_id or owner_id
        self._api_token = api_token
        self._http_client = http_client
        self._reconcile_lock = asyncio.Lock()

    @property
    def _headers(self) -> dict[str, str]:
        """Headers required to authenticate with the local Specter HTTP API."""
        headers = {"Content-Type": "application/json"}
        if self._api_token:
            headers["Authorization"] = f"Bearer {self._api_token}"
        return headers

    async def _get_client(self) -> httpx.AsyncClient:
        """Returns the managed or ambient HTTP client."""
        if self._http_client is not None:
            return self._http_client
        return httpx.AsyncClient(timeout=15.0)

    async def fetch_local_cameras(self) -> list[dict[str, Any]]:
        """Fetches the list of cameras currently configured in the local Specter engine."""
        url = f"{self._specter_api_url}/owners/{self._local_owner_id}/cameras"
        client = await self._get_client()
        should_close = self._http_client is None
        try:
            response = await client.get(url, headers=self._headers)
            response.raise_for_status()
            result: list[dict[str, Any]] = response.json()
            return result
        finally:
            if should_close:
                await client.aclose()

    async def push_local_cameras(self, connector: Any) -> list[dict[str, Any]]:
        """Pushes the local cameras catalog to the cloud backend over Socket.IO."""
        try:
            local_cameras = await self.fetch_local_cameras()
        except Exception as error:
            logger.error("Failed to fetch local cameras for push: %s", error)
            return []

        mapped: list[dict[str, Any]] = []
        for cam in local_cameras:
            meta = (
                cam.get("metadata", {}).get("fa", {})
                if isinstance(cam.get("metadata"), dict)
                else {}
            )
            mapped.append(
                {
                    "id": cam["id"],
                    "name": cam["name"],
                    "source_url": cam["source_url"],
                    "username": cam.get("username"),
                    "has_password": cam.get("has_password", False),
                    "location": meta.get("location"),
                    "created_by": meta.get("created_by") or self._owner_id,
                    "watchlist_ids": cam.get("watchlist_ids", []),
                    "detection_classes": cam.get("detection_classes", []),
                    "is_enabled": cam.get("is_enabled", True),
                    "desired_state": cam.get("desired_state", "stopped"),
                    "live_status": cam.get("live_status"),
                }
            )

        logger.info("Pushing %d local cameras to cloud backend", len(mapped))
        await connector.sio.emit("agent:cameras:sync", {"cameras": mapped}, namespace="/agent")
        return mapped

    async def start_local_camera(self, camera_id: str) -> bool:
        """Requests the local Specter engine to start a camera."""
        url = f"{self._specter_api_url}/owners/{self._local_owner_id}/cameras/{camera_id}/start"
        client = await self._get_client()
        should_close = self._http_client is None
        try:
            response = await client.post(url, headers=self._headers)
            response.raise_for_status()
            logger.info("Started local camera %s successfully", camera_id)
            return True
        except Exception as error:
            logger.error("Failed to start local camera %s: %s", camera_id, error)
            return False
        finally:
            if should_close:
                await client.aclose()

    async def stop_local_camera(self, camera_id: str) -> bool:
        """Requests the local Specter engine to stop a camera."""
        url = f"{self._specter_api_url}/owners/{self._local_owner_id}/cameras/{camera_id}/stop"
        client = await self._get_client()
        should_close = self._http_client is None
        try:
            response = await client.post(url, headers=self._headers)
            response.raise_for_status()
            logger.info("Stopped local camera %s successfully", camera_id)
            return True
        except Exception as error:
            logger.error("Failed to stop local camera %s: %s", camera_id, error)
            return False
        finally:
            if should_close:
                await client.aclose()

    async def start_camera(self, camera_id: str) -> None:
        """Starts a local camera."""
        await self.start_local_camera(camera_id)

    async def stop_camera(self, camera_id: str) -> None:
        """Stops a local camera."""
        await self.stop_local_camera(camera_id)

    async def reconcile(self, cloud_cameras: list[dict[str, Any]]) -> dict[str, int]:
        """Reconciles the local camera set against the desired state provided by the cloud backend.

        Args:
            cloud_cameras: Desired camera definitions received from fa-server.

        Returns:
            Dictionary with counts of created, updated, deleted, and unchanged cameras.
        """
        async with self._reconcile_lock:
            return await self._reconcile_unlocked(cloud_cameras)

    async def _reconcile_unlocked(self, cloud_cameras: list[dict[str, Any]]) -> dict[str, int]:
        """Performs camera reconciliation while the reconcile lock is held."""
        stats = {"created": 0, "updated": 0, "deleted": 0, "unchanged": 0}
        try:
            local_cameras = await self.fetch_local_cameras()
        except Exception as error:
            logger.error("Failed to fetch local cameras for reconciliation: %s", error)
            return stats

        local_by_id = {str(cam["id"]): cam for cam in local_cameras}
        local_by_name = {str(cam["name"]): cam for cam in local_cameras}
        cloud_by_id = {str(cam["id"]): cam for cam in cloud_cameras if "id" in cam}
        cloud_names = {str(cam["name"]) for cam in cloud_cameras if cam.get("name")}

        client = await self._get_client()
        should_close = self._http_client is None

        try:
            for cloud_cam in cloud_cameras:
                outcome = await self._reconcile_single_camera(
                    client, cloud_cam, local_by_id, local_by_name
                )
                if outcome is not None:
                    stats[outcome] += 1

            for local_id, local_cam in list(local_by_id.items()):
                if local_id not in cloud_by_id and local_cam.get("name") not in cloud_names:
                    await self._delete_local_camera(client, local_id)
                    stats["deleted"] += 1
        finally:
            if should_close:
                await client.aclose()

        logger.info("Camera reconciliation completed: %s", stats)
        return stats

    async def _reconcile_single_camera(
        self,
        client: httpx.AsyncClient,
        cloud_cam: dict[str, Any],
        local_by_id: dict[str, dict[str, Any]],
        local_by_name: dict[str, dict[str, Any]],
    ) -> str | None:
        """Creates or updates one cloud camera locally and indexes new creations."""
        cloud_id = str(cloud_cam.get("id", ""))
        cloud_name = str(cloud_cam.get("name", ""))
        if not cloud_name or not cloud_cam.get("source_url"):
            logger.warning("Skipping cloud camera missing name or source_url: id=%s", cloud_id)
            return None

        # Match by id or fallback to name if locally created
        matching_local = local_by_id.get(cloud_id) or local_by_name.get(cloud_name)
        if matching_local is None:
            created = await self._create_local_camera(client, cloud_cam)
            if created is None:
                return None
            created_id = str(created.get("id", ""))
            if created_id:
                local_by_id[created_id] = created
            if cloud_id:
                local_by_id[cloud_id] = created
            local_by_name[cloud_name] = created
            return "created"

        is_modified = await self._update_local_camera_if_needed(client, matching_local, cloud_cam)
        return "updated" if is_modified else "unchanged"

    async def _create_local_camera(
        self, client: httpx.AsyncClient, cloud_cam: dict[str, Any]
    ) -> dict[str, Any] | None:
        """Creates a camera on the local Specter engine and starts it if desired."""
        url = f"{self._specter_api_url}/owners/{self._local_owner_id}/cameras"
        body = {
            "name": cloud_cam.get("name"),
            "source_url": cloud_cam.get("source_url"),
            "credentials": cloud_cam.get("credentials"),
            "watchlist_ids": cloud_cam.get("watchlist_ids", []),
            "detection_classes": cloud_cam.get("detection_classes", []),
            "is_enabled": cloud_cam.get("is_enabled", True),
            "metadata": cloud_cam.get("metadata", {}),
        }
        try:
            response = await client.post(url, json=body, headers=self._headers)
            response.raise_for_status()
            created: dict[str, Any] = response.json()
            camera_id = created.get("id")
            logger.info("Created local camera '%s' (id: %s)", body["name"], camera_id)

            if cloud_cam.get("desired_state") == "running" and camera_id:
                owner = self._local_owner_id
                start_url = f"{self._specter_api_url}/owners/{owner}/cameras/{camera_id}/start"
                start_response = await client.post(start_url, headers=self._headers)
                start_response.raise_for_status()
                logger.info("Started local camera (id: %s)", camera_id)
            return created
        except Exception as error:
            logger.error("Failed to create local camera '%s': %s", cloud_cam.get("name"), error)
            return None

    async def _update_local_camera_if_needed(
        self,
        client: httpx.AsyncClient,
        local_cam: dict[str, Any],
        cloud_cam: dict[str, Any],
    ) -> bool:
        """Updates local camera settings if they differ from cloud desired state."""
        camera_id = str(local_cam["id"])
        changes: dict[str, Any] = {}

        for field in ("name", "source_url", "is_enabled"):
            if field in cloud_cam and cloud_cam[field] != local_cam.get(field):
                changes[field] = cloud_cam[field]

        if "watchlist_ids" in cloud_cam and sorted(cloud_cam["watchlist_ids"]) != sorted(
            local_cam.get("watchlist_ids", [])
        ):
            changes["watchlist_ids"] = cloud_cam["watchlist_ids"]

        if "detection_classes" in cloud_cam and sorted(cloud_cam["detection_classes"]) != sorted(
            local_cam.get("detection_classes", [])
        ):
            changes["detection_classes"] = cloud_cam["detection_classes"]

        is_modified = False
        if changes:
            patch_url = f"{self._specter_api_url}/owners/{self._local_owner_id}/cameras/{camera_id}"
            try:
                response = await client.patch(patch_url, json=changes, headers=self._headers)
                response.raise_for_status()
                logger.info("Updated local camera %s with changes %s", camera_id, changes)
                is_modified = True
            except Exception as error:
                logger.error("Failed to update local camera %s: %s", camera_id, error)

        # Check desired_state differences
        desired_state = cloud_cam.get("desired_state")
        current_state = local_cam.get("desired_state")
        if desired_state and desired_state != current_state:
            action = "start" if desired_state == "running" else "stop"
            owner = self._local_owner_id
            action_url = f"{self._specter_api_url}/owners/{owner}/cameras/{camera_id}/{action}"
            try:
                response = await client.post(action_url, headers=self._headers)
                response.raise_for_status()
                logger.info(
                    "Applied desired state '%s' to local camera %s", desired_state, camera_id
                )
                is_modified = True
            except Exception as error:
                logger.error("Failed to set camera %s to %s: %s", camera_id, action, error)

        return is_modified

    async def _delete_local_camera(self, client: httpx.AsyncClient, camera_id: str) -> None:
        """Stops and deletes a camera from the local Specter engine."""
        try:
            # First stop if running
            stop_url = (
                f"{self._specter_api_url}/owners/{self._local_owner_id}/cameras/{camera_id}/stop"
            )
            await client.post(stop_url, headers=self._headers)
        except Exception as error:
            logger.debug("Camera stop during deletion ignored: %s", error)

        try:
            delete_url = (
                f"{self._specter_api_url}/owners/{self._local_owner_id}/cameras/{camera_id}"
            )
            response = await client.delete(delete_url, headers=self._headers)
            response.raise_for_status()
            logger.info("Deleted local camera %s", camera_id)
        except Exception as error:
            logger.error("Failed to delete local camera %s: %s", camera_id, error)
