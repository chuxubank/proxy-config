"""Read client settings from pass without exposing backend output on failure."""

from ansible.errors import AnsibleError
from ansible.plugins.loader import lookup_loader
from ansible.plugins.lookup import LookupBase


class LookupModule(LookupBase):
    def run(self, terms, variables=None, **kwargs):
        try:
            passwordstore = lookup_loader.get(
                "community.general.passwordstore", loader=self._loader, templar=self._templar,
            )
            return passwordstore.run(terms, variables, **kwargs)
        except Exception:
            # passwordstore may include partial decrypted output in its exceptions.
            raise AnsibleError("Could not read client settings from the password store.") from None
