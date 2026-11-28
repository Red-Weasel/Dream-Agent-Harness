"""Noninteractive provider credentials for the configured Linux SecretService vault.

SecretStorage's convenience methods can create collections or execute prompts.
Only explicit ``unlock`` may prompt; passive operations refuse a returned prompt.
"""
from contextlib import closing, contextmanager

from .store import StoreLocked, StoreUnavailable


class PassiveSecretService:
    def __init__(self, backend):
        self.backend = backend

    @contextmanager
    def _collection(self, *, require_unlocked=True):
        import secretstorage
        from jeepney import DBusErrorResponse
        from secretstorage.collection import DEFAULT_COLLECTION
        from secretstorage.exceptions import LockedException

        try:
            with closing(secretstorage.dbus_init()) as bus:
                collection = secretstorage.Collection(
                    bus, getattr(self.backend, 'preferred_collection', DEFAULT_COLLECTION))
                if require_unlocked:
                    collection.ensure_not_locked()
                yield collection
        except StoreUnavailable:
            raise
        except LockedException:
            raise StoreLocked() from None
        except DBusErrorResponse as exc:
            if exc.name == 'org.freedesktop.Secret.Error.IsLocked':
                raise StoreLocked() from None
            raise StoreUnavailable() from None
        except Exception:
            raise StoreUnavailable() from None

    def get_password(self, service, username):
        with self._collection() as collection:
            for item in collection.search_items(self.backend._query(service, username)):
                # get_secret rechecks the item lock and never unlocks it.
                return item.get_secret().decode('utf-8')
        return None

    def set_password(self, service, username, password):
        from secretstorage.defines import SS_PREFIX
        from secretstorage.util import format_secret, open_session

        with self._collection() as collection:
            attributes = self.backend._query(service, username, application=self.backend.appid)
            session = open_session(collection.connection)
            secret = format_secret(session, password, 'text/plain')
            properties = {
                SS_PREFIX + 'Item.Label': ('s', f"Password for '{username}' on '{service}'"),
                SS_PREFIX + 'Item.Attributes': ('a{ss}', attributes),
            }
            collection.ensure_not_locked()
            item_path, prompt = collection._collection.call(
                'CreateItem', 'a{sv}(oayays)b', properties, secret, True)
            if prompt != '/' or item_path == '/':
                raise StoreLocked()

    def delete_password(self, service, username):
        with self._collection() as collection:
            for item in collection.search_items(self.backend._query(service, username)):
                item.ensure_not_locked()
                prompt, = item._item.call('Delete', '')
                if prompt != '/':
                    raise StoreLocked()
                return

    def unlock(self):
        from secretstorage.defines import SS_PATH
        from secretstorage.util import DBusAddressWrapper, SERVICE_IFACE, PROMPT_IFACE, exec_prompt

        with self._collection(require_unlocked=False) as collection:
            if not collection.is_locked():
                return
            service = DBusAddressWrapper(SS_PATH, SERVICE_IFACE, collection.connection)
            _unlocked, prompt = service.call('Unlock', 'ao', [collection.collection_path])
            if prompt != '/':
                try:
                    dismissed, _result = exec_prompt(collection.connection, prompt, timeout=120)
                except BaseException:
                    # A timed-out explicit action must not leave its dialog alive.
                    try:
                        DBusAddressWrapper(prompt, PROMPT_IFACE, collection.connection).call('Dismiss', '')
                    except Exception:
                        pass
                    raise
                if dismissed:
                    raise StoreLocked()
            if collection.is_locked():
                raise StoreLocked()
