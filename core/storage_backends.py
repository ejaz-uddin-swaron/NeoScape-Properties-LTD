import os
import posixpath
import uuid
import logging
from django.conf import settings
from supabase import create_client, Client

logger = logging.getLogger(__name__)


class FileValidationError(ValueError):
    """Raised when an uploaded file fails extension, MIME, size, or signature checks."""


class StorageServiceError(RuntimeError):
    """Raised when the remote storage backend is unavailable or fails an operation."""


ALLOWED_IMAGE_EXTENSIONS = frozenset({'.jpg', '.jpeg', '.png', '.webp', '.gif'})
ALLOWED_DOCUMENT_EXTENSIONS = frozenset({
    '.pdf', '.doc', '.docx', '.xls', '.xlsx', '.csv',
    '.jpg', '.jpeg', '.png', '.webp', '.gif',
})

ALLOWED_MIME_TYPES = {
    '.jpg': frozenset({'image/jpeg', 'image/pjpeg'}),
    '.jpeg': frozenset({'image/jpeg', 'image/pjpeg'}),
    '.png': frozenset({'image/png'}),
    '.webp': frozenset({'image/webp'}),
    '.gif': frozenset({'image/gif'}),
    '.pdf': frozenset({'application/pdf'}),
    '.doc': frozenset({'application/msword'}),
    '.docx': frozenset({'application/vnd.openxmlformats-officedocument.wordprocessingml.document'}),
    '.xls': frozenset({'application/vnd.ms-excel'}),
    '.xlsx': frozenset({'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'}),
    '.csv': frozenset({'text/csv', 'application/csv', 'text/plain'}),
}


class SupabaseStorage:
    def __init__(self):
        self.supabase_url = getattr(settings, 'SUPABASE_URL', None)
        self.service_role_key = getattr(settings, 'SUPABASE_SERVICE_ROLE_KEY', None)
        self._client = None
        self._ensured_buckets: set = set()

    @property
    def client(self) -> Client:
        if self._client is None and self.supabase_url and self.service_role_key:
            self._client = create_client(self.supabase_url, self.service_role_key)
        return self._client

    def _ensure_bucket(self, bucket_name: str, public: bool = True):
        """Create the storage bucket if it doesn't already exist."""
        if bucket_name in self._ensured_buckets:
            return
        if not self.client:
            return
        try:
            self.client.storage.get_bucket(bucket_name)
        except Exception:
            try:
                self.client.storage.create_bucket(
                    bucket_name,
                    options={"public": public}
                )
                logger.info("Created Supabase bucket: %s", bucket_name)
            except Exception as e:
                # Bucket may already exist (race condition) — that's fine
                logger.debug("Bucket create returned: %s", e)
        self._ensured_buckets.add(bucket_name)

    def _do_upload(self, bucket_name: str, file_path: str, file_content: bytes, content_type: str) -> str:
        """
        Upload bytes to Supabase Storage and return the public URL.
        Handles supabase-py v2+ API changes gracefully.
        """
        storage = self.client.storage.from_(bucket_name)

        # supabase-py v2+ uses 'file' kwarg; older versions used 'data'.
        # Try the modern signature first, fall back to the legacy one.
        try:
            storage.upload(
                path=file_path,
                file=file_content,
                file_options={"content-type": content_type}
            )
        except TypeError:
            # Fallback for older supabase-py that uses 'data' parameter
            storage.upload(
                path=file_path,
                data=file_content,
                file_options={"content-type": content_type}
            )

        # We already know the path we uploaded to — construct URL directly.
        # This is more reliable than parsing the upload response object,
        # which varies across supabase-py versions.
        public_url = storage.get_public_url(file_path)
        return public_url

    def _validate_upload(self, file, *, allowed_extensions, max_size: int, is_document: bool) -> tuple[str, bytes]:
        """Validate extension, MIME type, size, and magic bytes before touching Supabase."""
        file_name = getattr(file, 'name', '') or ''
        file_ext = os.path.splitext(file_name)[1].lower()
        if not file_ext or file_ext not in allowed_extensions:
            raise FileValidationError(f"Unsupported file type: {file_ext or 'unknown'}")

        raw_content_type = getattr(file, 'content_type', None) or ''
        content_type = raw_content_type.split(';', 1)[0].strip().lower()
        allowed_mimes = ALLOWED_MIME_TYPES.get(file_ext)
        if content_type and allowed_mimes and content_type not in allowed_mimes:
            raise FileValidationError(
                f"Unsupported MIME type '{content_type}' for {file_ext} file."
            )

        declared_size = getattr(file, 'size', None)
        if declared_size is not None and declared_size > max_size:
            raise FileValidationError(f"File too large. Max size: {max_size} bytes")

        if hasattr(file, 'seek'):
            try:
                file.seek(0)
            except (OSError, ValueError, AttributeError):
                logger.debug("Could not seek uploaded file to start", exc_info=True)
        file_content = file.read()
        if not file_content:
            raise FileValidationError("Uploaded file is empty.")
        if len(file_content) > max_size:
            raise FileValidationError(f"File too large. Max size: {max_size} bytes")

        self._validate_file_magic_bytes(file_content, file_ext, is_document=is_document)
        return file_ext, file_content

    def _upload_validated(
        self,
        file,
        *,
        bucket_name: str,
        folder: str,
        allowed_extensions,
        max_size: int,
        is_document: bool,
    ) -> tuple[str, str]:
        file_ext, file_content = self._validate_upload(
            file,
            allowed_extensions=allowed_extensions,
            max_size=max_size,
            is_document=is_document,
        )

        if not self.client:
            raise StorageServiceError(
                "Supabase client not configured. Check SUPABASE_URL and SUPABASE_SERVICE_ROLE_KEY."
            )

        clean_folder = (folder or '').strip().strip('/')
        if clean_folder:
            if '\\' in clean_folder or '\x00' in clean_folder or '..' in clean_folder.split('/'):
                raise FileValidationError("Invalid upload folder path.")
            clean_folder = posixpath.normpath(clean_folder)
            if clean_folder in ('.', ''):
                clean_folder = ''

        file_name = f"{uuid.uuid4().hex}{file_ext}"
        file_path = f"{clean_folder}/{file_name}" if clean_folder else file_name

        self._ensure_bucket(bucket_name)

        try:
            public_url = self._do_upload(
                bucket_name,
                file_path,
                file_content,
                self._get_content_type(file_ext),
            )
            return public_url, file_path
        except Exception as e:
            logger.exception("Storage upload failed for %s", getattr(file, 'name', 'unknown'))
            raise StorageServiceError(f"Storage upload failed: {e}") from e

    def upload_image(self, file, bucket_name: str = 'images', folder: str = '') -> str:
        max_size = getattr(settings, 'MAX_FILE_SIZE', 5 * 1024 * 1024)
        public_url, _ = self._upload_validated(
            file,
            bucket_name=bucket_name,
            folder=folder,
            allowed_extensions=ALLOWED_IMAGE_EXTENSIONS,
            max_size=max_size,
            is_document=False,
        )
        return public_url

    def upload_document_with_path(
        self,
        file,
        bucket_name: str = 'documents',
        folder: str = '',
        max_size: int | None = None,
        allowed_extensions=None,
    ) -> tuple[str, str]:
        resolved_max_size = max_size if max_size is not None else getattr(settings, 'MAX_FILE_SIZE', 5 * 1024 * 1024)
        resolved_extensions = allowed_extensions if allowed_extensions is not None else ALLOWED_DOCUMENT_EXTENSIONS
        return self._upload_validated(
            file,
            bucket_name=bucket_name,
            folder=folder,
            allowed_extensions=resolved_extensions,
            max_size=resolved_max_size,
            is_document=True,
        )

    def upload_document(self, file, bucket_name: str = 'documents', folder: str = '') -> str:
        public_url, _ = self.upload_document_with_path(file, bucket_name=bucket_name, folder=folder)
        return public_url

    def _validate_file_magic_bytes(self, content: bytes, ext: str, is_document: bool = False) -> None:
        """Validate content signature / magic bytes to block disguised malicious files."""
        if not content:
            raise FileValidationError("Uploaded file is empty.")

        # Check for known executable signatures
        if content.startswith(b'MZ') or content.startswith(b'\x7fELF') or content.startswith(b'!\x19\x01\x00'):
            raise FileValidationError("Security violation: Executable or binary payload detected.")

        if ext in {'.jpg', '.jpeg'}:
            if not content.startswith(b'\xff\xd8\xff'):
                raise FileValidationError("Invalid JPEG file signature.")
        elif ext == '.png':
            if not content.startswith(b'\x89PNG\r\n\x1a\n'):
                raise FileValidationError("Invalid PNG file signature.")
        elif ext == '.gif':
            if not (content.startswith(b'GIF87a') or content.startswith(b'GIF89a')):
                raise FileValidationError("Invalid GIF file signature.")
        elif ext == '.webp':
            if not (content[:4] == b'RIFF' and content[8:12] == b'WEBP'):
                raise FileValidationError("Invalid WebP file signature.")
        elif ext == '.pdf':
            if not content.startswith(b'%PDF'):
                raise FileValidationError("Invalid PDF file signature.")
        elif ext in {'.docx', '.xlsx'}:
            if not content.startswith(b'PK\x03\x04'):
                raise FileValidationError(f"Invalid Office OpenXML ({ext}) file signature.")

    def extract_storage_path(self, url_or_path: str, bucket_name: str) -> str:
        """Extract and sanitize a relative storage object path from a URL or raw path."""
        if not url_or_path or not isinstance(url_or_path, str):
            return ""
        value = url_or_path.strip()
        if not value:
            return ""
        marker = f"/object/public/{bucket_name}/"
        if marker in value:
            path = value.split(marker, 1)[-1]
        elif value.startswith(('http://', 'https://')):
            return ""
        else:
            path = value
        path = path.split('?', 1)[0].split('#', 1)[0].lstrip('/')
        if not path or '\\' in path or '\x00' in path:
            return ""
        parts = [part for part in path.split('/') if part]
        if not parts or any(part in ('.', '..') for part in parts):
            return ""
        return '/'.join(parts)

    def is_path_within_prefix(self, storage_path: str, expected_prefix: str) -> bool:
        """Return True only if storage_path is strictly inside expected_prefix without traversal."""
        if not storage_path or not expected_prefix:
            return False
        if '\\' in storage_path or '\x00' in storage_path or '\\' in expected_prefix or '\x00' in expected_prefix:
            return False
        path_parts = [p for p in storage_path.lstrip('/').split('/') if p]
        prefix_parts = [p for p in expected_prefix.strip('/').split('/') if p]
        if not path_parts or not prefix_parts:
            return False
        if any(p in ('.', '..') for p in path_parts) or any(p in ('.', '..') for p in prefix_parts):
            return False
        norm_path = posixpath.normpath('/'.join(path_parts))
        norm_prefix = posixpath.normpath('/'.join(prefix_parts)) + '/'
        return norm_path.startswith(norm_prefix) and len(norm_path) > len(norm_prefix)

    def delete_file(self, file_path: str, bucket_name: str = 'documents') -> bool:
        if not self.client:
            raise StorageServiceError("Supabase client not configured.")

        try:
            self.client.storage.from_(bucket_name).remove([file_path])
            return True
        except Exception as e:
            logger.warning("Delete failed for %s: %s", file_path, e)
            return False

    def delete_image(self, file_path: str, bucket_name: str = 'images') -> bool:
        return self.delete_file(file_path, bucket_name=bucket_name)

    def delete_file_from_url(self, url: str, bucket_name: str) -> bool:
        file_path = self.extract_storage_path(url, bucket_name)
        if not file_path:
            return False
        return self.delete_file(file_path, bucket_name=bucket_name)

    def _get_content_type(self, ext: str) -> str:
        content_types = {
            '.jpg': 'image/jpeg',
            '.jpeg': 'image/jpeg',
            '.png': 'image/png',
            '.webp': 'image/webp',
            '.gif': 'image/gif',
            '.pdf': 'application/pdf',
            '.doc': 'application/msword',
            '.docx': 'application/vnd.openxmlformats-officedocument.wordprocessingml.document',
            '.xls': 'application/vnd.ms-excel',
            '.xlsx': 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
            '.csv': 'text/csv',
        }
        return content_types.get(ext, 'application/octet-stream')

    def create_signed_url(self, file_path: str, bucket_name: str = 'documents', expires_in: int = 3600) -> str:
        if not self.client:
            return ""
        try:
            # Create private bucket if not ensured
            self._ensure_bucket(bucket_name, public=False)
            res = self.client.storage.from_(bucket_name).create_signed_url(file_path, expires_in)
            if isinstance(res, dict):
                return res.get('signedURL', res.get('signed_url', ''))
            return getattr(res, 'signed_url', str(res))
        except Exception as e:
            logger.error("Failed to create signed URL for path %s: %s", file_path, e)
            return ""


supabase_storage = SupabaseStorage()