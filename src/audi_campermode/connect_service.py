"""Shared UI/MCP operation ownership, safe queries and durable request IDs."""
from __future__ import annotations

import hashlib
import os
import threading
import uuid

from .auth0 import auth_status
from .account_reset import MARKER, clear_account_data, remove_private_file, reset_pending
from .config import private_write
from .private_storage import open_private
from .login_web import LoginFlow
from .operations import OperationStore, valid_id
from .service import Service
from .telemetry import SnapshotStore
from .vehicle import configure_vehicle, configured_vin, exclusive_runtime

STOP_COMMANDS = {'stop', 'camper_stop', 'simulation_stop'}
ERRORS = {'vehicle_busy','service_stopping','camper_unavailable','session_not_editable',
          'invalid_duration','invalid_battery_threshold','unsupported_control','confirm_stop_before_retry','operation_storage_failed'}


class ConnectService:
    def __init__(self, directory, *, vehicle=None, simulation=None, origin='http://localhost:8080'):
        if (vehicle is None) == (simulation is None):
            raise ValueError('exactly_one_backend_required')
        self.vehicle, self.simulation = vehicle, simulation
        self.directory, self.origin = directory, origin.rstrip("/")
        self.mode = 'live' if vehicle else 'simulation'
        self.store = OperationStore(directory / 'operations' / self.mode)
        self.login = LoginFlow(directory) if vehicle else None
        if vehicle and reset_pending(directory):
            try:
                with exclusive_runtime(directory):
                    clear_account_data(directory, self.store)
                    remove_private_file(directory, MARKER)
            except BaseException:
                self.store.close()
                raise
            vehicle.vehicle_configured = False
        identity = ''
        if vehicle:
            try:
                fd = open_private(directory / 'vehicle-id', protect=True)
                with os.fdopen(fd, 'r') as stream:
                    identity = stream.read(64).strip()
            except FileNotFoundError:
                pass
        self.snapshots = SnapshotStore(directory=directory / 'telemetry' / self.mode,
                                       binding=hashlib.sha256(identity.encode()).hexdigest(), private_value=identity)
        self.lock = threading.RLock()
        self.pending = {}
        self.storage_failed = False
        self._vehicle_setup_failed = False
        if vehicle:
            vehicle.completion_lock = self.lock
            vehicle.on_complete = self._complete
            vehicle.capture_full = True
            vehicle.snapshots = self.snapshots
            vehicle.snapshot_id = self.snapshots.latest_id()
            saved = self.snapshots.observation()
            if saved:
                vehicle._observation = saved['value']
                vehicle._observation_restored = True

    def configure_vehicle(self, value):
        """Save first-use identity without putting it in the operation ledger."""
        if self.vehicle is None:
            raise ValueError('vehicle_setup_unavailable')
        with self.lock, self.vehicle._lock:
            if self.vehicle._closing:
                raise ValueError('service_stopping')
            if self.pending or self.vehicle._operation is not None or self.vehicle._stop_pending:
                raise ValueError('vehicle_busy')
            configure_vehicle(self.directory, value)
            identity = configured_vin(self.directory)
            binding = hashlib.sha256(identity.encode()).hexdigest()
            if self.snapshots._binding != binding:
                self._vehicle_setup_failed = True
                self.vehicle.vehicle_configured = False
                replacement = SnapshotStore(directory=self.directory / 'telemetry' / self.mode,
                                            binding=binding, private_value=identity)
                self.snapshots.close()
                self.snapshots = replacement
                self.vehicle.snapshots = replacement
                self.vehicle.snapshot_id = replacement.latest_id()
                self.vehicle._observation = None
                self.vehicle._observation_restored = False
                self.vehicle._result = None
            self._vehicle_setup_failed = False
            self.vehicle.vehicle_configured = True
            return {'vehicle_configured': True}

    def reset_vehicle(self):
        """Clear local identity and login while preserving MCP access and request IDs."""
        if self.vehicle is None:
            raise ValueError('vehicle_setup_unavailable')
        with self.login.lock, self.lock, self.vehicle._lock:
            if self.vehicle._closing:
                raise ValueError('service_stopping')
            if (self.pending or self.vehicle._operation is not None or self.vehicle._stop_pending
                    or (self.vehicle._worker is not None and self.vehicle._worker.is_alive())):
                raise ValueError('vehicle_busy')
            with exclusive_runtime(self.directory):
                private_write(self.directory / MARKER, '1\n')
                self.login.pending = None
                self._vehicle_setup_failed = True
                self.vehicle.vehicle_configured = False
                self.snapshots.discard()
                self.vehicle.snapshot_id = None
                self.vehicle._observation = None
                self.vehicle._observation_restored = False
                self.vehicle._result = None
                self.vehicle._camper = None
                self.vehicle._camper_params = None
                self.vehicle._camper_done = False
                clear_account_data(self.directory, self.store)
                replacement = SnapshotStore(directory=self.directory / 'telemetry' / self.mode,
                                            binding=hashlib.sha256(b'').hexdigest())
                if replacement.storage_error:
                    replacement.close()
                    raise ValueError('account_reset_failed')
                self.snapshots = self.vehicle.snapshots = replacement
                remove_private_file(self.directory, MARKER)
                self._vehicle_setup_failed = False
                self.storage_failed = False
            return {'vehicle_configured': False, 'account_reset': True}

    def status(self):
        with self.lock:
            state = self.vehicle.status() if self.vehicle else self.simulation.status()
            try:
                auth = auth_status(self.directory) if self.vehicle else {}
            except Exception:
                auth = {'unavailable': True}
            return {'mode': self.mode, 'market': 'TW/zh', **({'vehicle':state} if self.vehicle else {'simulation':state}), 'audi': auth,
                    'active_operations': [{'operation_id': k, 'command': v['command'], 'source': v['source']}
                                          for k,v in self.pending.items()],
                    'snapshot': self.snapshots.metadata(state.get('snapshot_id')),
                    'telemetry_storage_failed':self.snapshots.storage_error,
                    'operation_storage_failed': self.storage_failed,
                    'account_reset_pending': bool(self.vehicle and reset_pending(self.directory)),
                    'recovery_required': self.storage_failed or self.store.recovery_required()}

    def capabilities(self):
        return {'mode': self.mode, 'vehicle_target': 'configured_private_vehicle',
                'implemented': ['vehicle_status','vehicle_refresh','climate_start','climate_stop',
                                'camper_start','camper_update','camper_stop'],
                'live_enabled': self.vehicle is not None,
                'camper_enabled': bool(self.vehicle and self.vehicle.camper_enabled),
                'future_start_reservations': False, 'climate_settings_write': False,
                'standalone_start_soc_gate': False, 'camper_max_hours': 24,
                'provider_capabilities': 'uninterpreted_provider_capabilities_not_exposed'}

    def get_operation(self, principal, **identifiers):
        with self.lock:
            record = self.store.get(principal, **identifiers)
            record['mode'] = self.mode
            if record['operation_id'] in self.pending:
                record['progress'] = self.vehicle.status() if self.vehicle else self.simulation.status()
            return record

    def _finish(self, operation_id, state, result):
        try:
            self.store.finish(operation_id, state, result)
        except Exception:
            self.storage_failed = True

    def _complete(self, report):
        # Called after VehicleService releases its lock. Never invert lock order.
        with self.lock:
            stopped = (report.get('single_stop') == 'confirmed_off' or report.get('cleanup_stop') == 'confirmed'
                       or report.get('camper', {}).get('stop_confirmed') is True)
            for operation_id, item in self.pending.items():
                stop = item['command'] in STOP_COMMANDS
                result = report if stop else report.get('interrupted_operation', report)
                success = stopped if stop else not (result.get('error') or result.get('camper', {}).get('cleanup_error') or
                                                    result.get('camper', {}).get('phase') == 'error')
                self._finish(operation_id, 'succeeded' if success else 'failed', result)
            self.pending.clear()
            if stopped:
                try:
                    self.store.clear_recovery()
                except Exception:
                    self.storage_failed = True

    def tick(self):
        if self.simulation:
            self.simulation.tick()
            status = self.simulation.status()
            if status['phase'] in {'stopped', 'error'}:
                self._complete({'camper': status, 'error': {'code': status['error']} if status.get('error') else None})

    def _stop_without_tracking(self, command):
        if self.vehicle:
            if command == 'camper_stop':
                self.vehicle.camper_stop({})
            else:
                self.vehicle.submit('stop', {})
        else:
            self.simulation.stop()

    def submit(self, command, payload, *, principal='ui', request_id=None, source='ui'):
        # Validate before persisting intent: unknown caller fields (including
        # identifiers or credentials) must never enter the operation database.
        if not isinstance(payload, dict):
            raise ValueError('unsupported_control')
        if command in {'camper', 'simulation_start'}:
            Service.parameters(payload)
        elif command == 'camper_update':
            if set(payload) != {'session_id','total_minutes','min_battery_percent'}:
                raise ValueError('unsupported_control')
            valid_id(payload['session_id'])
            Service.parameters({k:v for k,v in payload.items() if k != 'session_id'})
        elif command not in {'read','refresh','start'} | STOP_COMMANDS or payload:
            raise ValueError('unsupported_control')
        request_id = uuid.uuid4().hex if request_id is None else request_id
        with self.lock:
            if self.vehicle and reset_pending(self.directory):
                raise ValueError('account_reset_incomplete')
            if self._vehicle_setup_failed and command not in STOP_COMMANDS:
                raise ValueError('configure_vehicle_first')
            try:
                record, created = self.store.begin(principal, request_id, command, payload, source)
            except ValueError:
                raise
            except Exception:
                self.storage_failed = True
                if command in STOP_COMMANDS:
                    self._stop_without_tracking(command)
                    return {'accepted': True, 'tracking_error': 'operation_storage_failed',
                            'operation_id': None, 'state': 'outcome_unknown', 'mode': self.mode}
                raise ValueError('operation_storage_failed') from None
            if not created:
                return {**record, 'mode': self.mode, 'accepted': record['state'] not in {'failed','outcome_unknown'}, 'deduplicated': True}
            operation_id = record['operation_id']
            try:
                if command in STOP_COMMANDS and payload:
                    raise ValueError('unsupported_control')
                if command in {'start','camper','simulation_start'} and self.storage_failed:
                    raise ValueError('operation_storage_failed')
                if command in {'camper','simulation_start'} and self.store.recovery_required():
                    raise ValueError('confirm_stop_before_retry')
                if self.pending and command not in STOP_COMMANDS | {'camper_update'}:
                    raise ValueError('vehicle_busy')
                if command == 'camper_update':
                    if not self.vehicle:
                        raise ValueError('camper_unavailable')
                    self.vehicle.camper_update(payload)
                    status = self.vehicle.status()
                    result = {'settings': {k:status['camper'][k] for k in ('session_id','total_seconds','min_battery_percent','remaining_seconds')},
                              'stop_pending': not status['camper']['active'],
                              'camper_operation_id': next(iter(self.pending), None)}
                    self._finish(operation_id, 'succeeded', result)
                elif command == 'camper_stop' and self.vehicle and self.vehicle.status()['operation'] != 'camper':
                    self._finish(operation_id, 'succeeded', {'outcome':'no_active_camper', 'stop_confirmed':False})
                else:
                    self.pending[operation_id] = {'command':command, 'source':source}
                    if self.vehicle:
                        if command == 'camper':
                            self.vehicle.camper_start(payload)
                        elif command == 'camper_stop':
                            self.vehicle.camper_stop(payload)
                        else:
                            self.vehicle.submit(command, payload)
                    elif command == 'simulation_start':
                        self.simulation.start(payload)
                    elif command == 'simulation_stop':
                        self.simulation.stop()
                    else:
                        raise ValueError('unsupported_control')
                    self.store.finish(operation_id, 'running', None)
            except Exception as error:
                self.pending.pop(operation_id, None)
                code = str(error) if isinstance(error, ValueError) and str(error) in ERRORS else 'operation_failed_check_status'
                self._finish(operation_id, 'failed', {'error':{'code':code}})
                # If durable transition failed after dispatch, cancel starts through existing owner.
                if not isinstance(error, ValueError) and command in {'start','camper','simulation_start'}:
                    self.storage_failed = True
                    self._stop_without_tracking('stop')
            record = self.store.get(principal, operation_id=operation_id)
            return {**record, 'mode': self.mode, 'accepted': record['state'] != 'failed', 'poll_after_seconds': 2}

    def close(self):
        self.snapshots.close()
        self.store.close()
