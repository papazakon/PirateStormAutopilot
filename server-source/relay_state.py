"""Persistent configuration and reconnect health for one relay.

This module has no socket or protocol parsing. It preserves the existing relay
method surface while giving state ownership one explicit boundary.
"""

import asyncio
from copy import deepcopy
import logging
import time
from pathlib import Path

try:
    from .profile_store import ProfileStore, new_profile
    from .server_autopilot import validate_autopilot_config
    from .server_runtime import canonical_groups, timings
except ImportError:
    from profile_store import ProfileStore, new_profile
    from server_autopilot import validate_autopilot_config
    from server_runtime import canonical_groups, timings


LOG = logging.getLogger('ps-game-relay')


def server_ballad_policy(request):
    """Only enable and mode belong to the desktop, even for legacy snapshots."""
    if not isinstance(request, dict):
        raise ValueError('invalid autopilot control')
    return validate_autopilot_config({
        'mode': request.get('mode', 'bonus_fast'),
        'enabled': request.get('enabled', False),
    })


class SettingsUnavailable(OSError):
    """A settings change could not be committed to persistent storage."""


class RelayState:
    def _initialize_relay_state(self, state_file):
        self.state_file = Path(state_file) if state_file is not None else None
        self.group_profiles = {}
        self.upstream_failure_streak = 0
        self.upstream_block_until = 0.0
        self.upstream_last_failure = 0.0
        self.state_dirty = False
        self.state_error = ''
        self.state_saved_at = 0.0
        self.invalid_profiles = {}
        self._profile_store = ProfileStore(self.state_file) if self.state_file else None
        self._state_read_only = False
        self.persistence_task = None
        self._profile_locks = {}
        self._load_state()

    _new_profile = staticmethod(new_profile)

    def profile_for(self, uid):
        return self.group_profiles.setdefault(int(uid), self._new_profile())

    def profile_snapshot(self, uid):
        """Return a detached profile for one control transaction."""
        return deepcopy(self.profile_for(uid))

    def profile_lock(self, uid):
        """Serialize revisions for one account while leaving others independent."""
        uid = int(uid)
        return self._profile_locks.setdefault(uid, asyncio.Lock())

    def install_profile(self, uid, profile):
        self.group_profiles[int(uid)] = profile

    def _load_state(self):
        if self._profile_store is None:
            return
        try:
            profiles, backoff = self._profile_store.load(canonical_groups, timings)
        except (OSError, ValueError, TypeError, OverflowError, RecursionError) as error:
            self._state_read_only = True
            self.state_error = str(error)
            LOG.error('state file is read-only after load failure (%s)', type(error).__name__)
            return
        self.group_profiles = profiles
        self.invalid_profiles = self._profile_store.invalid
        if self.invalid_profiles:
            LOG.warning('preserved %d invalid profiles', len(self.invalid_profiles))
        (self.upstream_failure_streak, self.upstream_block_until,
         self.upstream_last_failure) = backoff
        self._state_read_only = False
        self.state_error = ''

    def _save_state(self):
        if self._profile_store is None:
            self.state_dirty = False
            return True
        self.state_dirty = True
        if self._state_read_only:
            return False
        try:
            self._profile_store.save(
                self.group_profiles, self.upstream_failure_streak,
                self.upstream_block_until, self.upstream_last_failure)
        except (OSError, ValueError, TypeError, OverflowError, RecursionError) as error:
            if str(error) != self.state_error:
                LOG.error('state save failed (%s)', type(error).__name__)
            self.state_error = str(error)
            return False
        self.state_dirty = False
        self.state_error = ''
        self.state_saved_at = time.time()
        return True

    def _require_state_saved(self, uid):
        # A storage fault must never prevent stopping an active feature.
        # Only acknowledge persistence for a profile we actually saved.
        if self._state_read_only or str(uid) in self.invalid_profiles:
            raise SettingsUnavailable('settings storage unavailable')
        if self.state_dirty and not self._save_state():
            raise SettingsUnavailable('automation state was not persisted')

    async def _persistence_loop(self):
        try:
            while True:
                await asyncio.sleep(1)
                if self.state_dirty and not self._state_read_only:
                    self._save_state()
        except asyncio.CancelledError:
            pass

    def runtime_armed_changed(self, uid, armed):
        if uid is None:
            return
        profile = self.profile_for(uid)
        armed = set(armed)
        if profile.get('armed', set()) != armed:
            profile['armed'] = armed
            self._save_state()

    def runtime_repair_one_shot_completed(self, uid):
        if uid is None:
            return
        profile = self.profile_for(uid)
        profile['repair_enabled'] = False
        profile['repair_one_shot'] = False
        profile['repair_revision'] = max(
            int(profile.get('repair_revision', 0)) + 1, time.time_ns())
        self._save_state()
        self.event('repair_one_shot_completed', uid=uid,
                   repair_revision=profile['repair_revision'])

    def upstream_backoff_remaining(self):
        return max(0.0, self.upstream_block_until - time.time())

    def record_upstream_failure(self, uid=None):
        now = time.time()
        if now - self.upstream_last_failure > 900:
            self.upstream_failure_streak = 0
        self.upstream_failure_streak = min(
            20, self.upstream_failure_streak + 1)
        delay = 30
        self.upstream_last_failure = now
        self.upstream_block_until = max(self.upstream_block_until, now + delay)
        self._save_state()
        self.event('upstream_reconnect_blocked', uid=uid,
                   failure_streak=self.upstream_failure_streak,
                   delay_seconds=delay)

    def record_upstream_success(self):
        if not (self.upstream_failure_streak or self.upstream_block_until):
            return
        self.upstream_failure_streak = 0
        self.upstream_block_until = 0.0
        self.upstream_last_failure = 0.0
        self._save_state()
        self.event('upstream_reconnect_restored')

    @staticmethod
    def runtime_profile(session, profile):
        """Use server defaults on each connection. Never inherit enable state."""
        override = vars(session).get('autopilot_override')
        if override is not None and override[0] == session.uid:
            _, revision, settings = override
        else:
            revision = 0
            settings = server_ballad_policy({'mode': profile.get('autopilot', {}).get('mode', 'bonus_fast')})
        return dict(profile, autopilot=settings, autopilot_revision=revision)

    @staticmethod
    def _automation_status(session, profile):
        profile = RelayState.runtime_profile(session, profile)
        runtime = (session.automation.status() if session.automation is not None
                   else {'armed': sorted(profile.get('armed', set())),
                         'busy': False, 'busy_name': '', 'history': [],
                         'repair_enabled': profile.get('repair_enabled', False),
                         'repair_distance': profile.get('repair_distance', False),
                         'repair_timings': profile.get('repair_timings', {}),
                         'repair_active': False, 'repair_pending': False,
                         'repair_delay_ms': profile.get('repair_delay_ms', 1000),
                         'repair_one_shot': profile.get('repair_one_shot', False),
                         'autopilot': profile.get('autopilot', {}),
                         'autopilot_enabled': bool(
                             profile.get('autopilot', {}).get('enabled')),
                         'autopilot_active': False,
                         'autopilot_mode': profile.get(
                             'autopilot', {}).get('mode', 'bonus_fast'),
                         'autopilot_settings': {
                             key: value for key, value in
                             profile.get('autopilot', {}).items()
                             if key not in ('enabled', 'mode')},
                         'autopilot_npcs': 0, 'autopilot_chests': 0})
        runtime.setdefault('autopilot', profile.get('autopilot', {}))
        runtime.setdefault('autopilot_enabled', bool(
            runtime['autopilot'].get('enabled')))
        runtime.setdefault('autopilot_active', False)
        runtime.setdefault('autopilot_mode',
                           runtime['autopilot'].get('mode', 'bonus_fast'))
        runtime.setdefault('autopilot_settings', {
            key: value for key, value in runtime['autopilot'].items()
            if key not in ('enabled', 'mode')})
        runtime.setdefault('autopilot_npcs', 0)
        runtime.setdefault('autopilot_chests', 0)
        # Completion of a single run can change the set without a control write.
        # Give these snapshots an order too, so a late ACK cannot resurrect it.
        signature = tuple(sorted(runtime.get('armed', ())))
        if signature != vars(session).get('_reported_armed', None):
            session._reported_armed = signature
            session.group_snapshot_no = vars(session).get('group_snapshot_no', 0) + 1
        runtime.update(catalog_ready=bool(session.automation is not None and
                                           getattr(session, 'automation_configured', False)),
                       state_revision=profile.get('state_revision', 0),
                       group_switch_floor=vars(session).get('group_switch_floor',
                                                  profile.get('state_revision', 0)),
                       group_switch_revisions=dict(vars(session).get('group_switch_revisions', {})),
                       group_snapshot_no=vars(session).get('group_snapshot_no', 0),
                       groups_revision=profile.get('groups_revision', 0),
                       group_hash=profile.get('group_hash', ''),
                       repair_revision=profile.get('repair_revision', 0),
                       autopilot_revision=profile.get('autopilot_revision', 0),
                       repair_one_shot=runtime.get(
                           'repair_one_shot', profile.get('repair_one_shot', False)),
                       map_id=getattr(session, 'map_id', None),
                       map_size=(list(session.map_size)
                                 if getattr(session, 'map_size', None) is not None
                                 else None),
                       bonus_wave=getattr(session, 'bonus_wave', 0))
        return runtime
