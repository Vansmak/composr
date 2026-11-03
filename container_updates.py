# container_updates.py - Update management for containers managed by Composr

import os
import json
import time
import logging
import requests
import subprocess
import shutil
import socket
import re
from datetime import datetime, timezone
from typing import Dict, List, Optional, Tuple
import docker
import yaml
from concurrent.futures import ThreadPoolExecutor, as_completed

from functions import resolve_compose_file_path

logger = logging.getLogger(__name__)

class ContainerUpdateManager:
    def __init__(self, compose_dir, extra_compose_dirs, metadata_dir='/app'):
        self.compose_dir = compose_dir
        self.extra_compose_dirs = extra_compose_dirs if extra_compose_dirs else []
        self.metadata_dir = metadata_dir
        self.update_cache_file = os.path.join(metadata_dir, 'container_updates_cache.json')
        self.update_settings_file = os.path.join(metadata_dir, 'container_update_settings.json')
        # Kept apart from the settings file: every settings save writes the whole
        # settings dict back from a worker's in-memory copy, which would clobber it.
        self.auto_update_state_file = os.path.join(metadata_dir, 'auto_update_state.json')

        self.default_settings = {
            'auto_check_enabled': True,
            'check_interval_hours': 6,
            'notify_on_updates': True,
            'auto_update_enabled': False,  # Safer default
            'auto_update_schedule': 'manual',  # manual, daily, weekly
            'auto_update_hour': 4,  # local hour (container TZ) for the nightly run
            # Never auto-updated (exact container names) - still checked and shown, and
            # can be updated by hand. Immich ships breaking changes in normal releases.
            'auto_update_exclude_containers': ['immich_server', 'immich_machine_learning'],
            # Optional: POSTed a JSON summary after a nightly run that updated or failed
            # something - {"source", "title", "message", "type"}
            'notify_webhook_url': '',
            'exclude_patterns': ['dev', 'test'],  # Skip these tags
            'exclude_container_patterns': [],  # Skip containers matching these name patterns
            'include_patterns': ['stable', 'main', 'prod', r'^\d+\.\d+\.\d+$'],  # Add version regex
            'backup_before_update': True,
            'rollback_on_failure': True,
            'max_concurrent_updates': 3,
            'scheduled_repull_enabled': False,
            'repull_interval_hours': 24,
            'repull_tags': ['latest', 'main', 'stable'],
        }

        self.settings = self.load_settings()

    def load_settings(self) -> Dict:
        """Load container update settings"""
        try:
            if os.path.exists(self.update_settings_file):
                with open(self.update_settings_file, 'r') as f:
                    settings = json.load(f)
                    return {**self.default_settings, **settings}
            return self.default_settings
        except Exception as e:
            logger.error(f"Failed to load container update settings: {e}")
            return self.default_settings

    def save_settings(self):
        """Save container update settings"""
        try:
            with open(self.update_settings_file, 'w') as f:
                json.dump(self.settings, f, indent=2)
        except Exception as e:
            logger.error(f"Failed to save container update settings: {e}")

    def load_auto_update_state(self) -> Dict:
        try:
            if os.path.exists(self.auto_update_state_file):
                with open(self.auto_update_state_file, 'r') as f:
                    return json.load(f)
        except Exception as e:
            logger.error(f"Failed to load auto-update state: {e}")
        return {}

    def save_auto_update_state(self, state: Dict):
        try:
            with open(self.auto_update_state_file, 'w') as f:
                json.dump(state, f, indent=2)
        except Exception as e:
            logger.error(f"Failed to save auto-update state: {e}")

    def auto_update_due(self) -> bool:
        """True once per night, during the configured local hour. A night
        missed because Composr was down is skipped, not run late in the day."""
        if not self.settings.get('auto_update_enabled', False):
            return False
        now = datetime.now()
        if now.hour != int(self.settings.get('auto_update_hour', 4)):
            return False
        return self.load_auto_update_state().get('last_run_date') != now.date().isoformat()

    def mark_auto_update_run(self, result: Dict):
        self.save_auto_update_state({
            'last_run_date': datetime.now().date().isoformat(),
            'last_run': time.time(),
            'last_result': result
        })

    def build_container_info(self, container, host_name: str) -> Dict:
        """The record update checks work from, for one docker-py container."""
        labels = container.labels or {}

        # Get image information
        image_info = self.parse_image_name(container.image.tags[0] if container.image.tags else container.image.id)

        repo_digests = container.image.attrs.get('RepoDigests', [])
        image_digest = repo_digests[0].split('@')[1] if repo_digests else None

        container_info = {
            'id': container.short_id,
            'name': container.name,
            'host': host_name,
            'status': container.status,
            'image_full': container.image.tags[0] if container.image.tags else container.image.id,
            'image_name': image_info['name'],
            'image_tag': image_info['tag'],
            'image_registry': image_info['registry'],
            'image_namespace': image_info['namespace'],
            'image_digest': image_digest,
            'compose_project': labels.get('com.docker.compose.project'),
            'compose_service': labels.get('com.docker.compose.service'),
            'compose_file': labels.get('com.docker.compose.project.config_files'),
            'created': container.attrs.get('Created', ''),
            'is_compose_managed': bool(labels.get('com.docker.compose.project')),
            'update_available': False,
            'latest_version': None,
            'last_checked': None
        }
        return container_info

    def get_all_containers_with_images(self, host_manager) -> List[Dict]:
        """Get all containers with their current image information"""
        all_containers = []

        hosts_status = host_manager.get_hosts_status()

        for host_name, status_info in hosts_status.items():
            if status_info['connected']:
                client = host_manager.get_client(host_name)
                if client:
                    try:
                        containers = client.containers.list(all=True)

                        for container in containers:
                            all_containers.append(self.build_container_info(container, host_name))

                    except Exception as e:
                        logger.error(f"Failed to get containers from host {host_name}: {e}")

        return all_containers

    def parse_image_name(self, image_full: str) -> Dict:
        """Parse Docker image name into components"""
        try:
            # Handle different image formats:
            # nginx:latest
            # nginx:1.21
            # docker.io/nginx:latest
            # ghcr.io/user/app:v1.0.0
            # localhost:5000/myapp:latest

            if '@sha256:' in image_full:
                # Handle digest format
                image_full = image_full.split('@')[0]

            # Split registry/namespace and image:tag
            parts = image_full.split('/')

            if '.' in parts[0] or ':' in parts[0] or parts[0] == 'localhost':
                # Has registry
                registry = parts[0]
                if len(parts) == 2:
                    # registry/image:tag
                    image_part = parts[1]
                    namespace = None
                else:
                    # registry/namespace/image:tag
                    namespace = '/'.join(parts[1:-1])
                    image_part = parts[-1]
            else:
                # No explicit registry (Docker Hub)
                registry = 'docker.io'
                if len(parts) == 1:
                    # image:tag (official image)
                    image_part = parts[0]
                    namespace = 'library'
                else:
                    # user/image:tag
                    namespace = '/'.join(parts[:-1])
                    image_part = parts[-1]

            # Split image name and tag
            if ':' in image_part:
                image_name, tag = image_part.rsplit(':', 1)
            else:
                image_name = image_part
                tag = 'latest'

            return {
                'registry': registry,
                'namespace': namespace,
                'name': image_name,
                'tag': tag,
                'full_name': f"{namespace}/{image_name}" if namespace else image_name
            }

        except Exception as e:
            logger.error(f"Failed to parse image name {image_full}: {e}")
            return {
                'registry': 'unknown',
                'namespace': None,
                'name': image_full,
                'tag': 'unknown',
                'full_name': image_full
            }

    def check_for_container_updates(self, containers: List[Dict]) -> Dict:
        """Check for available updates for all containers"""
        try:
            logger.info(f"Checking for updates on {len(containers)} containers...")

            update_results = {
                'total_checked': len(containers),
                'updates_available': 0,
                'check_errors': 0,
                'containers': {},
                'last_check': time.time()
            }

            # Use thread pool for concurrent checks
            max_workers = min(self.settings['max_concurrent_updates'], len(containers))

            with ThreadPoolExecutor(max_workers=max_workers) as executor:
                # Submit all update checks
                future_to_container = {
                    executor.submit(self.check_single_container_update, container): container
                    for container in containers
                }

                # Collect results
                for future in as_completed(future_to_container):
                    container = future_to_container[future]
                    container_id = f"{container['host']}:{container['name']}"

                    try:
                        result = future.result()
                        update_results['containers'][container_id] = result

                        if result['update_available']:
                            update_results['updates_available'] += 1

                    except Exception as e:
                        logger.error(f"Update check failed for {container_id}: {e}")
                        update_results['check_errors'] += 1
                        update_results['containers'][container_id] = {
                            'update_available': False,
                            'error': str(e),
                            'last_checked': time.time()
                        }

            # Cache results
            self.save_update_cache(update_results)

            logger.info(f"Update check complete: {update_results['updates_available']} updates available")
            return update_results

        except Exception as e:
            logger.error(f"Failed to check for container updates: {e}")
            return {
                'total_checked': 0,
                'updates_available': 0,
                'check_errors': 1,
                'containers': {},
                'error': str(e),
                'last_check': time.time()
            }

    def check_single_container_update(self, container: Dict) -> Dict:
        """Check for updates for a single container"""
        try:
            image_info = {
                'registry': container['image_registry'],
                'namespace': container.get('image_namespace'),
                'name': container['image_name'],
                'tag': container['image_tag']
            }

            # Skip certain tags based on settings
            if self.should_skip_image(image_info, container['name']):
                return {
                    'update_available': False,
                    'reason': 'skipped_by_settings',
                    'current_tag': image_info['tag'],
                    'last_checked': time.time()
                }

            # GHCR (and any future digest-capable registry) is checked by
            # comparing manifest digests, which works regardless of what
            # the tag looks like - so it's handled before tag classification.
            if image_info['registry'] == 'ghcr.io':
                return self.check_ghcr_update(container, image_info)

            # Check different update strategies based on image tag
            if image_info['tag'] in ['latest', 'main', 'master', 'stable']:
                # For latest-style tags, check if image has been updated
                return self.check_latest_tag_update(container, image_info)

            elif self.is_version_tag(image_info['tag']):
                # For version tags, check for newer versions
                return self.check_version_tag_update(container, image_info)

            else:
                # For other tags, just check if image exists and has updates
                return self.check_generic_tag_update(container, image_info)

        except Exception as e:
            logger.error(f"Failed to check updates for {container['name']}: {e}")
            return {
                'update_available': False,
                'error': str(e),
                'last_checked': time.time()
            }

    def should_skip_image(self, image_info: Dict, container_name: str = '') -> bool:
        """Check if image should be skipped based on settings"""
        tag = image_info['tag']

        # Check tag exclude patterns
        for pattern in self.settings['exclude_patterns']:
            if re.search(pattern, tag):
                return True

        # Check container name exclude patterns
        if container_name:
            for pattern in self.settings.get('exclude_container_patterns', []):
                if re.search(pattern, container_name):
                    return True

        # If include patterns are specified, only include matching ones
        if self.settings['include_patterns']:
            for pattern in self.settings['include_patterns']:
                if re.search(pattern, tag):
                    return False
            return True  # Skip if doesn't match any include pattern

        return False

    def is_version_tag(self, tag: str) -> bool:
        """Check if tag looks like a version number"""
        # Match patterns like: 1.0.0, v1.0.0, 2.1, v2.1, 1.0.0-beta, etc.
        version_patterns = [
            r'^v?\d+\.\d+\.\d+',  # 1.0.0, v1.0.0
            r'^v?\d+\.\d+',       # 1.0, v1.0
            r'^v?\d+',            # 1, v1
            r'^\d+\.\d+\.\d+',    # 1.0.0
        ]

        for pattern in version_patterns:
            if re.match(pattern, tag):
                return True
        return False

    def check_latest_tag_update(self, container: Dict, image_info: Dict) -> Dict:
        """Check if a 'latest' style tag has been updated"""
        try:
            # For Docker Hub images, check the last_updated field
            if image_info['registry'] == 'docker.io':
                return self.check_dockerhub_update(container, image_info)

            # For other registries, try registry API
            return self.check_registry_update(container, image_info)

        except Exception as e:
            logger.debug(f"Latest tag check failed for {container['name']}: {e}")
            return {
                'update_available': False,
                'error': str(e),
                'last_checked': time.time()
            }

    @staticmethod
    def _parse_timestamp(value: str) -> datetime:
        """Parse an ISO-8601 timestamp whose fractional-second digit count
        doesn't match what datetime.fromisoformat accepts on this Python
        version - Docker Hub's API and the Docker Engine's container
        'Created' field (nanosecond precision) both produce fractional
        digit counts fromisoformat rejects on Python < 3.11."""
        value = value.replace('Z', '+00:00')
        match = re.match(r'^(.*?)(\.\d+)?([+-]\d{2}:\d{2})?$', value)
        base, frac, offset = match.groups()
        if frac:
            frac = frac[1:7].ljust(6, '0')  # truncate/pad to microseconds
            value = f"{base}.{frac}{offset or ''}"
        else:
            value = f"{base}{offset or ''}"
        return datetime.fromisoformat(value)

    def check_dockerhub_update(self, container: Dict, image_info: Dict) -> Dict:
        """Check Docker Hub for image updates"""
        try:
            # Docker Hub API v2
            if image_info.get('namespace') == 'library':
                # Official image
                url = f"https://registry.hub.docker.com/v2/repositories/library/{image_info['name']}/tags/{image_info['tag']}"
            else:
                # User/org image
                url = f"https://registry.hub.docker.com/v2/repositories/{image_info['namespace']}/{image_info['name']}/tags/{image_info['tag']}"

            response = requests.get(url, timeout=10)
            response.raise_for_status()

            data = response.json()
            remote_updated = data.get('last_updated', '')

            # Compare with container creation time
            if remote_updated:
                remote_time = self._parse_timestamp(remote_updated)
                container_time = self._parse_timestamp(container['created'])

                update_available = remote_time > container_time

                return {
                    'update_available': update_available,
                    'current_tag': image_info['tag'],
                    'remote_updated': remote_updated,
                    'container_created': container['created'],
                    'check_method': 'dockerhub_api',
                    'last_checked': time.time()
                }

            return {
                'update_available': False,
                'reason': 'no_timestamp_data',
                'last_checked': time.time()
            }

        except requests.RequestException as e:
            logger.debug(f"Docker Hub API request failed: {e}")
            return {
                'update_available': False,
                'error': f'Docker Hub API error: {str(e)}',
                'last_checked': time.time()
            }

    def check_version_tag_update(self, container: Dict, image_info: Dict) -> Dict:
        """Check for newer version tags"""
        try:
            # Get all tags for the image
            available_tags = self.get_available_tags(image_info)

            if not available_tags:
                return {
                    'update_available': False,
                    'reason': 'could_not_fetch_tags',
                    'last_checked': time.time()
                }

            current_version = image_info['tag']
            latest_version = self.find_latest_version_tag(available_tags, current_version)

            if latest_version and latest_version != current_version:
                return {
                    'update_available': True,
                    'current_tag': current_version,
                    'latest_tag': latest_version,
                    'available_tags': available_tags[:10],  # Limit for response size
                    'check_method': 'version_comparison',
                    'last_checked': time.time()
                }

            return {
                'update_available': False,
                'current_tag': current_version,
                'latest_tag': current_version,
                'check_method': 'version_comparison',
                'last_checked': time.time()
            }

        except Exception as e:
            logger.debug(f"Version tag check failed: {e}")
            return {
                'update_available': False,
                'error': str(e),
                'last_checked': time.time()
            }

    def get_available_tags(self, image_info: Dict) -> List[str]:
        """Get all available tags for an image"""
        try:
            if image_info['registry'] == 'docker.io':
                return self.get_dockerhub_tags(image_info)
            else:
                # For other registries, would need specific implementations
                return []

        except Exception as e:
            logger.debug(f"Failed to get tags for {image_info['name']}: {e}")
            return []

    def get_dockerhub_tags(self, image_info: Dict) -> List[str]:
        """Get tags from Docker Hub"""
        try:
            if image_info.get('namespace') == 'library':
                url = f"https://registry.hub.docker.com/v2/repositories/library/{image_info['name']}/tags/"
            else:
                url = f"https://registry.hub.docker.com/v2/repositories/{image_info['namespace']}/{image_info['name']}/tags/"

            all_tags = []

            # Docker Hub paginates results
            while url:
                response = requests.get(url, timeout=10)
                response.raise_for_status()

                data = response.json()
                tags = [tag['name'] for tag in data.get('results', [])]
                all_tags.extend(tags)

                url = data.get('next')  # Next page

                # Limit to avoid excessive API calls
                if len(all_tags) > 100:
                    break

            return all_tags

        except Exception as e:
            logger.debug(f"Failed to get Docker Hub tags: {e}")
            return []

    def find_latest_version_tag(self, tags: List[str], current_tag: str) -> Optional[str]:
        """Find the latest version tag from a list of tags"""
        try:
            # Filter to version-like tags only
            version_tags = [tag for tag in tags if self.is_version_tag(tag)]

            if not version_tags:
                return None

            # Sort versions (simple string sort works for most cases)
            # For more complex version sorting, could use packaging.version
            version_tags.sort(key=self.version_sort_key, reverse=True)

            # Find latest that's newer than current
            current_sort_key = self.version_sort_key(current_tag)

            for tag in version_tags:
                if self.version_sort_key(tag) > current_sort_key:
                    return tag

            return None

        except Exception as e:
            logger.debug(f"Failed to find latest version: {e}")
            return None

    def version_sort_key(self, version: str):
        """Create sort key for version string"""
        try:
            # Remove 'v' prefix if present
            clean_version = version.lstrip('v')

            # Split into parts and convert to integers where possible
            parts = []
            for part in clean_version.split('.'):
                # Extract numeric part
                numeric_part = re.match(r'(\d+)', part)
                if numeric_part:
                    parts.append(int(numeric_part.group(1)))
                else:
                    parts.append(0)

            # Pad to ensure consistent comparison
            while len(parts) < 3:
                parts.append(0)

            return tuple(parts)

        except Exception:
            # Fallback to string comparison
            return (version,)

    def check_generic_tag_update(self, container: Dict, image_info: Dict) -> Dict:
        """Check for updates on non-version, non-latest tags"""
        # For generic tags, we can't easily determine if updates are available
        # unless we check image digests, which requires registry API access
        return {
            'update_available': False,
            'reason': 'generic_tag_no_check',
            'current_tag': image_info['tag'],
            'last_checked': time.time()
        }

    def check_ghcr_update(self, container: Dict, image_info: Dict) -> Dict:
        """Check ghcr.io for updates by comparing manifest digests.

        Unlike Docker Hub's 'last_updated' timestamp, GHCR's registry API has
        no reliable per-tag modification time, so this compares the remote
        manifest digest for the current tag against the digest of the image
        actually running - which works for any tag ('latest', 'release', a
        version number, whatever), not just moving tags."""
        try:
            local_digest = container.get('image_digest')
            if not local_digest:
                return {
                    'update_available': False,
                    'reason': 'no_local_digest',
                    'last_checked': time.time()
                }

            repo = f"{image_info['namespace']}/{image_info['name']}"
            tag = image_info['tag']

            token_resp = requests.get(
                f"https://ghcr.io/token?scope=repository:{repo}:pull&service=ghcr.io",
                timeout=10
            )
            token_resp.raise_for_status()
            token = token_resp.json().get('token')

            manifest_resp = requests.get(
                f"https://ghcr.io/v2/{repo}/manifests/{tag}",
                headers={
                    'Authorization': f'Bearer {token}',
                    'Accept': 'application/vnd.docker.distribution.manifest.list.v2+json, '
                              'application/vnd.oci.image.index.v1+json, '
                              'application/vnd.docker.distribution.manifest.v2+json, '
                              'application/vnd.oci.image.manifest.v1+json'
                },
                timeout=10
            )
            if manifest_resp.status_code == 404:
                return {
                    'update_available': False,
                    'reason': 'tag_not_found_on_registry',
                    'current_tag': tag,
                    'last_checked': time.time()
                }
            manifest_resp.raise_for_status()
            remote_digest = manifest_resp.headers.get('Docker-Content-Digest')

            if not remote_digest:
                return {
                    'update_available': False,
                    'reason': 'no_remote_digest',
                    'last_checked': time.time()
                }

            return {
                'update_available': remote_digest != local_digest,
                'current_tag': tag,
                'local_digest': local_digest,
                'remote_digest': remote_digest,
                'check_method': 'ghcr_digest',
                'last_checked': time.time()
            }

        except requests.RequestException as e:
            logger.debug(f"GHCR API request failed for {repo if 'repo' in locals() else image_info.get('name')}: {e}")
            return {
                'update_available': False,
                'error': f'GHCR API error: {str(e)}',
                'last_checked': time.time()
            }

    def check_registry_update(self, container: Dict, image_info: Dict) -> Dict:
        """Check non-Docker Hub, non-ghcr.io registries for updates"""
        # Implementation would depend on the specific registry API
        # Azure Container Registry, quay.io, etc. have different APIs
        return {
            'update_available': False,
            'reason': 'registry_not_supported',
            'last_checked': time.time()
        }

    def save_update_cache(self, update_results: Dict):
        """Save update check results to cache"""
        try:
            with open(self.update_cache_file, 'w') as f:
                json.dump(update_results, f, indent=2)
        except Exception as e:
            logger.error(f"Failed to save update cache: {e}")

    def load_update_cache(self) -> Dict:
        """Load cached update results"""
        try:
            if os.path.exists(self.update_cache_file):
                with open(self.update_cache_file, 'r') as f:
                    return json.load(f)
        except Exception as e:
            logger.debug(f"Failed to load update cache: {e}")

        return {'containers': {}, 'last_check': 0}

    @staticmethod
    def strip_host_prefix(container_id: str, host: str) -> str:
        """Accept the update cache's "host:name" key as well as a plain container
        name/ID - the cache is keyed that way, and callers have passed the key
        straight through, which Docker then rejects as "No such container"."""
        prefix = f"{host}:"
        if container_id.startswith(prefix):
            return container_id[len(prefix):]
        return container_id

    def update_container(self, container_id: str, host: str, target_tag: str, host_manager) -> Dict:
        """Update a specific container to a new tag"""
        try:
            container_id = self.strip_host_prefix(container_id, host)
            logger.info(f"Updating container {container_id} on {host} to {target_tag}")

            client = host_manager.get_client(host)
            if not client:
                return {
                    'success': False,
                    'error': f'Host {host} not available'
                }

            container = client.containers.get(container_id)

            # Check if it's a compose-managed container
            labels = container.labels or {}
            if labels.get('com.docker.compose.project'):
                result = self.update_compose_container(container, target_tag, host, host_manager)
                if result.get('success'):
                    self.recheck_container(container.name, host, host_manager)
                return result

            # No compose file to redeploy from. update_standalone_container would
            # remove the container and rebuild it from a partial config (dropping
            # devices, capabilities, extra networks, GPU access...) with no way
            # back if the new one fails, so leave it alone and say so.
            logger.warning(f"Skipping update of {container.name}: not compose-managed")
            return {
                'success': False,
                'skipped': True,
                'error': f'{container.name} is not managed by a compose file, so Composr '
                         f'cannot safely recreate it - update this one manually'
            }

        except Exception as e:
            logger.error(f"Failed to update container {container_id}: {e}")
            return {
                'success': False,
                'error': str(e)
            }

    def update_compose_container(self, container, target_tag: str, host: str, host_manager) -> Dict:
        """Update a compose-managed container"""
        try:
            labels = container.labels
            project = labels.get('com.docker.compose.project')
            service = labels.get('com.docker.compose.service')
            config_file = labels.get('com.docker.compose.project.config_files')

            if not all([project, service, config_file]):
                return {
                    'success': False,
                    'error': 'Missing compose metadata'
                }

            # The label reflects wherever docker-compose was actually invoked from on
            # the host (e.g. /home/joe/docker/media/docker-compose.yml); this app sees
            # that same directory tree at self.compose_dir instead (e.g. /app/docker),
            # so the raw label path won't exist here even though the file does - resolve
            # it the same way the rest of the app does rather than checking it directly.
            resolved_config_file = resolve_compose_file_path(config_file, self.compose_dir, self.extra_compose_dirs, logger)
            if not resolved_config_file:
                return {
                    'success': False,
                    'error': f'Compose file not found: {config_file}'
                }

            # Update the compose file
            update_result = self.update_compose_file_image(resolved_config_file, service, target_tag)

            if not update_result['success']:
                return update_result

            # Deploy the updated compose
            deploy_result = self.deploy_updated_compose(resolved_config_file, service, host, host_manager)

            # Nothing was recreated, so put the compose file back the way it was
            # rather than leaving it pointing at an image that never pulled.
            if deploy_result.get('pull_failed'):
                shutil.copyfile(update_result['backup_file'], resolved_config_file)
                logger.info(f"Restored {resolved_config_file} after failed pull for {service}")

            return deploy_result

        except Exception as e:
            logger.error(f"Failed to update compose container: {e}")
            return {
                'success': False,
                'error': str(e)
            }

    def update_compose_file_image(self, compose_file: str, service: str, target_tag: str) -> Dict:
        """Update image tag in compose file, preserving formatting and comments"""
        try:
            # Read original content
            with open(compose_file, 'r') as f:
                original_content = f.read()

            # Backup original file
            backup_file = f"{compose_file}.backup-{int(time.time())}"
            with open(backup_file, 'w') as f:
                f.write(original_content)

            # Validate service and get current image via yaml parse (read-only)
            compose_data = yaml.safe_load(original_content)

            if 'services' not in compose_data or service not in compose_data['services']:
                return {
                    'success': False,
                    'error': f'Service {service} not found in compose file'
                }

            service_config = compose_data['services'][service]

            if 'image' not in service_config:
                return {
                    'success': False,
                    'error': f'No image specified for service {service}'
                }

            current_image = service_config['image']
            image_parts = current_image.split(':')

            if len(image_parts) >= 2:
                new_image = ':'.join(image_parts[:-1]) + ':' + target_tag
            else:
                new_image = current_image + ':' + target_tag

            # Replace image in file text to preserve formatting and comments
            new_content = self._replace_image_in_text(original_content, service, current_image, new_image)

            if new_content is None:
                return {
                    'success': False,
                    'error': f'Could not locate image line for service {service} in compose file'
                }

            with open(compose_file, 'w') as f:
                f.write(new_content)

            logger.info(f"Updated {service} image: {current_image} -> {new_image}")

            return {
                'success': True,
                'backup_file': backup_file,
                'old_image': current_image,
                'new_image': new_image
            }

        except Exception as e:
            logger.error(f"Failed to update compose file: {e}")
            return {
                'success': False,
                'error': str(e)
            }

    def _replace_image_in_text(self, content: str, service: str, old_image: str, new_image: str) -> Optional[str]:
        """Replace image tag in compose file text while preserving formatting"""
        # Fast path: if the old image string is unique in the file, just replace it
        if content.count(old_image) == 1:
            return content.replace(old_image, new_image)

        # Slow path: find the service section and replace only within it
        lines = content.split('\n')
        in_service = False
        service_indent = None
        result_lines = []
        replaced = False

        for line in lines:
            if replaced:
                result_lines.append(line)
                continue

            stripped = line.lstrip()
            current_indent = len(line) - len(stripped)

            # Detect service header (e.g., "  myservice:" or "myservice:")
            if stripped == f'{service}:':
                in_service = True
                service_indent = current_indent
                result_lines.append(line)
                continue

            if in_service:
                # We've left the service block if indentation dropped back to service level
                if stripped and not stripped.startswith('#') and current_indent <= service_indent:
                    in_service = False
                    result_lines.append(line)
                    continue

                # Replace the image line within this service
                if stripped.startswith('image:') and old_image in line:
                    result_lines.append(line.replace(old_image, new_image, 1))
                    replaced = True
                    continue

            result_lines.append(line)

        return '\n'.join(result_lines) if replaced else None

    def deploy_updated_compose(self, compose_file: str, service: str, host: str, host_manager) -> Dict:
        """Deploy updated compose configuration"""
        try:
            compose_dir = os.path.dirname(compose_file)
            compose_filename = os.path.basename(compose_file)

            # Setup environment for compose command
            env = os.environ.copy()

            # Set DOCKER_HOST for remote hosts
            if host != 'local':
                host_info = host_manager.get_host_info(host) if hasattr(host_manager, 'get_host_info') else None
                if host_info:
                    docker_url = host_info.get('url', '')
                    if docker_url:
                        env['DOCKER_HOST'] = docker_url
                    else:
                        logger.warning(f"No URL found for host {host}, deploying to local Docker")
                else:
                    logger.warning(f"Could not get info for host {host}, deploying to local Docker")

            # Pull new image
            pull_cmd = ['docker-compose', '-f', compose_filename, 'pull', service]
            pull_result = subprocess.run(
                pull_cmd,
                cwd=compose_dir,
                env=env,
                capture_output=True,
                text=True,
                timeout=300
            )

            # A failed pull must fail the update: recreating anyway just restarts the
            # same old image and reports success, so the update never happens and
            # the "update available" flag never clears.
            if pull_result.returncode != 0:
                logger.error(f"Pull failed for {service}: {pull_result.stderr}")
                return {
                    'success': False,
                    'pull_failed': True,
                    'error': f'Image pull failed for {service} - container left unchanged: {pull_result.stderr.strip()}'
                }

            # Recreate the service
            up_cmd = ['docker-compose', '-f', compose_filename, 'up', '-d', '--force-recreate', service]
            up_result = subprocess.run(
                up_cmd,
                cwd=compose_dir,
                env=env,
                capture_output=True,
                text=True,
                timeout=300
            )

            if up_result.returncode == 0:
                return {
                    'success': True,
                    'message': f'Successfully updated and restarted {service}',
                    'output': up_result.stdout
                }

            # See repull_compose_container's identical fix below for why this
            # retry-after-cleanup exists - same --force-recreate-on-a-fixed-
            # container_name failure mode, same fix, this is just the
            # auto-update path's copy of it rather than the scheduled-repull
            # path's.
            conflict_match = re.search(
                r'container name "/[^"]+" is already in use by container "([a-f0-9]+)"',
                up_result.stderr
            )
            if conflict_match:
                stale_id = conflict_match.group(1)
                logger.warning(f"Recreate of {service} hit a stale container from a previous failed "
                                f"recreate ({stale_id}) - removing it and retrying once.")
                try:
                    client = host_manager.get_client(host)
                    if client:
                        stale_container = client.containers.get(stale_id)
                        if stale_container.status != 'running':
                            stale_container.remove(force=True)
                        else:
                            return {'success': False, 'error': f'Deploy failed: {up_result.stderr}', 'output': up_result.stdout}
                except docker.errors.NotFound:
                    pass
                except Exception as cleanup_error:
                    logger.error(f"Failed to remove stale container {stale_id} for {service}: {cleanup_error}")
                    return {'success': False, 'error': f'Deploy failed: {up_result.stderr}', 'output': up_result.stdout}

                retry_result = subprocess.run(up_cmd, cwd=compose_dir, env=env, capture_output=True, text=True, timeout=300)
                if retry_result.returncode == 0:
                    return {
                        'success': True,
                        'message': f'Successfully updated and restarted {service} (after clearing a stale container)',
                        'output': retry_result.stdout
                    }
                return {'success': False, 'error': f'Deploy failed after retry: {retry_result.stderr}', 'output': retry_result.stdout}

            return {
                'success': False,
                'error': f'Deploy failed: {up_result.stderr}',
                'output': up_result.stdout
            }

        except subprocess.TimeoutExpired:
            return {
                'success': False,
                'error': 'Update deployment timed out'
            }
        except Exception as e:
            logger.error(f"Failed to deploy updated compose: {e}")
            return {
                'success': False,
                'error': str(e)
            }

    def update_standalone_container(self, container, target_tag: str, client) -> Dict:
        """Update a standalone (non-compose) container"""
        try:
            # Get container configuration
            container_config = container.attrs

            # Build new image name
            current_image = container_config['Config']['Image']
            image_parts = current_image.split(':')

            if len(image_parts) >= 2:
                new_image = ':'.join(image_parts[:-1]) + ':' + target_tag
            else:
                new_image = current_image + ':' + target_tag

            # Pull new image
            try:
                client.images.pull(new_image)
            except Exception as e:
                return {
                    'success': False,
                    'error': f'Failed to pull image {new_image}: {str(e)}'
                }

            # Stop and remove old container
            was_running = container.status == 'running'
            if was_running:
                container.stop()

            old_name = container.name
            container.remove()

            # Recreate container with new image
            host_config = container_config.get('HostConfig', {})
            config = container_config.get('Config', {})

            new_container = client.containers.run(
                image=new_image,
                name=old_name,
                detach=True,
                ports=host_config.get('PortBindings', {}),
                volumes=host_config.get('Binds', []),
                environment=config.get('Env', []),
                restart_policy=host_config.get('RestartPolicy', {}),
                network_mode=host_config.get('NetworkMode', 'default'),
                command=config.get('Cmd'),
                entrypoint=config.get('Entrypoint'),
                working_dir=config.get('WorkingDir'),
                labels=config.get('Labels', {})
            )

            return {
                'success': True,
                'message': f'Successfully updated {old_name} to {new_image}',
                'old_image': current_image,
                'new_image': new_image,
                'new_container_id': new_container.short_id
            }

        except Exception as e:
            logger.error(f"Failed to update standalone container: {e}")
            return {
                'success': False,
                'error': str(e)
            }

    def should_scheduled_repull(self, container: Dict) -> bool:
        """Check if container should be repulled on schedule"""
        try:
            # Must be enabled
            if not self.settings.get('scheduled_repull_enabled', False):
                return False

            # Skip if explicitly excluded
            image_info = self.parse_image_name(container['image_full'])
            if self.should_skip_image(image_info, container['name']):
                return False

            # Check repull patterns
            repull_tags = self.settings.get('repull_tags', ['latest', 'main', 'stable'])
            if repull_tags:
                current_tag = image_info.get('tag', '')
                tag_matches = any(pattern.lower() in current_tag.lower() for pattern in repull_tags)
                if not tag_matches:
                    return False

            # Check if enough time has passed since last repull
            last_repull = container.get('last_repull', 0)
            repull_interval = self.settings.get('repull_interval_hours', 24) * 3600

            return (time.time() - last_repull) >= repull_interval

        except Exception as e:
            logger.error(f"Error checking scheduled repull for {container['name']}: {e}")
            return False

    def auto_update_skip_reason(self, container: Dict) -> Optional[str]:
        """Why the nightly run won't touch a flagged container, or None if it will."""
        if container.get('status') != 'running':
            # `up` on a stopped or inactive-profile service would start it
            return 'not running'
        if not container.get('is_compose_managed'):
            return 'not managed by a compose file - update manually'
        if container['name'] in self.settings.get('auto_update_exclude_containers', []):
            return 'on the never-auto-update list'
        if container['host'] == 'local' and container['id'] == socket.gethostname()[:len(container['id'])]:
            # Recreating Composr would kill this run halfway through
            return 'this is Composr itself'
        return None

    def refresh_container(self, container_id: str, host: str, host_manager) -> Dict:
        """Pull the container's current tag again and recreate it from its compose
        file - the nightly run's update. Same deploy path as a manual update (a
        failed pull fails without recreating), minus the compose-file rewrite,
        since the tag doesn't change."""
        try:
            client = host_manager.get_client(host)
            if not client:
                return {'success': False, 'error': f'Host {host} not available'}

            container = client.containers.get(container_id)
            labels = container.labels or {}
            service = labels.get('com.docker.compose.service')
            config_file = labels.get('com.docker.compose.project.config_files')
            if not (labels.get('com.docker.compose.project') and service and config_file):
                return {'success': False, 'skipped': True,
                        'error': f'{container.name} is not managed by a compose file - update manually'}

            resolved_config_file = resolve_compose_file_path(config_file, self.compose_dir, self.extra_compose_dirs, logger)
            if not resolved_config_file:
                return {'success': False, 'error': f'Compose file not found: {config_file}'}

            return self.deploy_updated_compose(resolved_config_file, service, host, host_manager)

        except Exception as e:
            logger.error(f"Failed to refresh container {container_id}: {e}")
            return {'success': False, 'error': str(e)}

    def recheck_container(self, container_id: str, host: str, host_manager):
        """Re-run the update check for one container and fix its entry in the
        cache, so a container that was just updated stops showing as outdated
        until the next full check."""
        try:
            client = host_manager.get_client(host)
            if not client:
                return
            container = self.build_container_info(client.containers.get(container_id), host)
            result = self.check_single_container_update(container)

            cache = self.load_update_cache()
            containers = cache.setdefault('containers', {})
            containers[f"{host}:{container['name']}"] = result
            cache['updates_available'] = sum(1 for c in containers.values() if c.get('update_available'))
            self.save_update_cache(cache)
        except Exception as e:
            logger.error(f"Failed to re-check {container_id} after update: {e}")

    def notify_auto_update_result(self, result: Dict):
        """Send the nightly run's summary to notify_webhook_url, if one is set.
        Quiet nights (nothing updated or failed) send nothing."""
        url = (self.settings.get('notify_webhook_url') or '').strip()
        if not url or not (result.get('updated') or result.get('failed')):
            return

        lines = []
        if result.get('updated'):
            lines.append(f"Updated: {', '.join(result['updated'])}")
        if result.get('failed'):
            lines.append("Failed: " + '; '.join(f"{f['name']} ({f['error'][:200]})" for f in result['failed']))
        if result.get('skipped'):
            lines.append("Skipped: " + ', '.join(f"{s['name']} ({s['reason']})" for s in result['skipped']))

        try:
            response = requests.post(url, json={
                'source': 'Composr',
                'title': 'Nightly container updates',
                'message': '\n'.join(lines),
                'type': 'warning' if result.get('failed') else 'info'
            }, timeout=15)
            response.raise_for_status()
        except requests.RequestException as e:
            logger.error(f"Failed to send auto-update notification: {e}")

    def perform_auto_updates(self, host_manager) -> Dict:
        """Nightly auto-update: update only the containers a fresh update check
        flags, one at a time, by pulling their current tag again."""
        updated, failed, skipped = [], [], []
        try:
            logger.info("Performing nightly auto-update of flagged containers...")

            containers = self.get_all_containers_with_images(host_manager)
            update_results = self.check_for_container_updates(containers) if containers else {'containers': {}}

            for container in containers:
                container_key = f"{container['host']}:{container['name']}"
                if not update_results['containers'].get(container_key, {}).get('update_available'):
                    continue

                reason = self.auto_update_skip_reason(container)
                if reason:
                    skipped.append({'name': container['name'], 'reason': reason})
                    logger.info(f"Auto-update skipping {container['name']}: {reason}")
                    continue

                logger.info(f"Auto-updating {container['name']} on {container['host']}")
                result = self.refresh_container(container['id'], container['host'], host_manager)
                if result.get('success'):
                    updated.append(container['name'])
                    self.recheck_container(container['name'], container['host'], host_manager)
                else:
                    failed.append({'name': container['name'], 'error': result.get('error', 'unknown error')})
                    logger.error(f"Auto-update failed for {container['name']}: {result.get('error')}")

        except Exception as e:
            logger.error(f"Error in perform_auto_updates: {e}")
            failed.append({'name': '(nightly run)', 'error': str(e)})

        return {
            'auto_updates': len(updated),
            'repulls': 0,
            'errors': len(failed),
            'updated': updated,
            'failed': failed,
            'skipped': skipped,
            'timestamp': time.time()
        }

    def repull_container(self, container_id: str, host: str, host_manager) -> Dict:
        """Repull same version of container (for latest tags, etc.)"""
        try:
            client = host_manager.get_client(host)
            if not client:
                return {'success': False, 'error': f'Host {host} not available'}

            container = client.containers.get(container_id)
            current_image = container.image.tags[0] if container.image.tags else container.image.id

            logger.info(f"Repulling {current_image} for container {container.name}")

            # Check if it's compose-managed
            labels = container.labels or {}
            if labels.get('com.docker.compose.project'):
                # Use compose to repull
                return self.repull_compose_container(container, host, host_manager)

            # Same as updates: no compose file to recreate from, and the standalone
            # rebuild drops devices, capabilities, networks... - leave it alone.
            logger.warning(f"Skipping repull of {container.name}: not compose-managed")
            return {'success': False, 'skipped': True,
                    'error': f'{container.name} is not managed by a compose file, so Composr '
                             f'cannot safely recreate it - repull this one manually'}

        except Exception as e:
            logger.error(f"Failed to repull container {container_id}: {e}")
            return {'success': False, 'error': str(e)}

    def repull_compose_container(self, container, host: str, host_manager) -> Dict:
        """Repull compose-managed container"""
        try:
            labels = container.labels
            project = labels.get('com.docker.compose.project')
            service = labels.get('com.docker.compose.service')
            config_file = labels.get('com.docker.compose.project.config_files')

            if not all([project, service, config_file]):
                return {'success': False, 'error': 'Missing compose metadata or file'}

            # See update_compose_container for why the raw label path needs resolving
            # against self.compose_dir rather than checking it directly.
            resolved_config_file = resolve_compose_file_path(config_file, self.compose_dir, self.extra_compose_dirs, logger)
            if not resolved_config_file:
                return {'success': False, 'error': f'Compose file not found: {config_file}'}

            # Use compose to pull and recreate
            compose_dir = os.path.dirname(resolved_config_file)
            compose_filename = os.path.basename(resolved_config_file)

            # Setup environment
            env = os.environ.copy()
            env["COMPOSE_PROJECT_NAME"] = project

            # Set DOCKER_HOST for remote hosts
            if host != 'local':
                host_info = host_manager.get_host_info(host) if hasattr(host_manager, 'get_host_info') else None
                if host_info:
                    docker_url = host_info.get('url', '')
                    if docker_url:
                        env['DOCKER_HOST'] = docker_url

            # Pull latest image
            pull_cmd = ['docker-compose', '-f', compose_filename, 'pull', service]
            pull_result = subprocess.run(pull_cmd, cwd=compose_dir, env=env, capture_output=True, text=True, timeout=300)

            # Same rule as an update: a failed pull fails the repull rather than
            # recreating on the old image and reporting success.
            if pull_result.returncode != 0:
                logger.error(f"Pull failed for {service}: {pull_result.stderr}")
                return {'success': False,
                        'error': f'Image pull failed for {service} - container left unchanged: {pull_result.stderr.strip()}'}

            # Recreate service
            up_cmd = ['docker-compose', '-f', compose_filename, 'up', '-d', '--force-recreate', service]
            up_result = subprocess.run(up_cmd, cwd=compose_dir, env=env, capture_output=True, text=True, timeout=300)

            if up_result.returncode == 0:
                return {'success': True, 'message': f'Successfully repulled {service}'}

            # --force-recreate on a service pinned to a fixed container_name
            # briefly renames the old container out of the way while it
            # creates the new one, then removes the old one - if that gets
            # interrupted (this whole process restarting mid-recreate, a
            # concurrent recreate of the same service, etc.), the
            # hash-prefixed leftover blocks every future recreate with the
            # exact same "name already in use" conflict forever, since
            # nothing ever cleans it up. Confirmed in production: sonarr and
            # jellyfin were left fully removed and sabnzbd stuck at Created
            # after this looped unattended (2026-07-17 incident). One bounded
            # retry after removing *only* the specific container the daemon
            # named in the conflict - never a broader sweep - is enough to
            # break the loop without turning this into a general-purpose
            # cleanup pass.
            conflict_match = re.search(
                r'container name "/[^"]+" is already in use by container "([a-f0-9]+)"',
                up_result.stderr
            )
            if conflict_match:
                stale_id = conflict_match.group(1)
                logger.warning(f"Recreate of {service} hit a stale container from a previous failed "
                                f"recreate ({stale_id}) - removing it and retrying once.")
                try:
                    client = host_manager.get_client(host)
                    if client:
                        stale_container = client.containers.get(stale_id)
                        # Only ever remove it if it's not actually running -
                        # a running container being "in the way" of a name
                        # it doesn't hold is not a state this conflict error
                        # can describe, but checking costs nothing and this
                        # must never remove a live container.
                        if stale_container.status != 'running':
                            stale_container.remove(force=True)
                        else:
                            return {'success': False, 'error': f'Recreate failed: {up_result.stderr}'}
                except docker.errors.NotFound:
                    pass  # already gone - fine, proceed to retry
                except Exception as cleanup_error:
                    logger.error(f"Failed to remove stale container {stale_id} for {service}: {cleanup_error}")
                    return {'success': False, 'error': f'Recreate failed: {up_result.stderr}'}

                retry_result = subprocess.run(up_cmd, cwd=compose_dir, env=env, capture_output=True, text=True, timeout=300)
                if retry_result.returncode == 0:
                    return {'success': True, 'message': f'Successfully repulled {service} (after clearing a stale container)'}
                return {'success': False, 'error': f'Recreate failed after retry: {retry_result.stderr}'}

            return {'success': False, 'error': f'Recreate failed: {up_result.stderr}'}

        except Exception as e:
            logger.error(f"Failed to repull compose container: {e}")
            return {'success': False, 'error': str(e)}

    def repull_standalone_container(self, container, current_image: str, client) -> Dict:
        """Repull standalone container with same image tag"""
        try:
            # Pull the same image tag
            client.images.pull(current_image)

            # Get container config
            container_config = container.attrs
            host_config = container_config.get('HostConfig', {})
            config = container_config.get('Config', {})

            # Stop and remove old container
            was_running = container.status == 'running'
            if was_running:
                container.stop()

            old_name = container.name
            container.remove()

            # Create new container with same config
            new_container = client.containers.run(
                image=current_image,
                name=old_name,
                detach=True,
                ports=host_config.get('PortBindings', {}),
                volumes=host_config.get('Binds', []),
                environment=config.get('Env', []),
                restart_policy=host_config.get('RestartPolicy', {}),
                network_mode=host_config.get('NetworkMode', 'default'),
                command=config.get('Cmd'),
                entrypoint=config.get('Entrypoint'),
                working_dir=config.get('WorkingDir'),
                labels=config.get('Labels', {})
            )

            return {
                'success': True,
                'message': f'Successfully repulled {old_name}',
                'new_container_id': new_container.short_id
            }

        except Exception as e:
            logger.error(f"Failed to repull standalone container: {e}")
            return {'success': False, 'error': str(e)}
