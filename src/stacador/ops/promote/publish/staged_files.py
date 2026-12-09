"""The files a promotion run has prepared but not yet put in the tier."""

from stacador.utils.store import Store


class StagedFiles:
    """Files held in memory by their final URL until the run publishes them."""

    def __init__(self, target_root: str, store: Store) -> None:
        """Start with nothing staged."""
        self.target_root = target_root
        self.store = store
        self.files: dict[str, tuple[bytes, str]] = {}

    def add(self, url: str, content: bytes, content_type: str) -> None:
        """Stage one file by its final URL."""
        self.files[url] = (content, content_type)

    def publish(self, tmp_dir: str) -> None:
        """Write every staged file under a temporary folder, then move each into place."""
        for url, (content, content_type) in self.files.items():
            self.store.write(tmp_dir + url[len(self.target_root) :], content, content_type)
        for url in self.files:
            self.store.move(tmp_dir + url[len(self.target_root) :], url)
