"""
Strict server-side SVG validation and allowlist-based sanitization for tenant and
admin signature payloads.
"""

import math
import re
import xml.etree.ElementTree as ET
import xml.parsers.expat as expat

try:
    import defusedxml.ElementTree as DefusedET
    from defusedxml.common import DefusedXmlException
except ImportError:  # pragma: no cover - fallback when defusedxml is absent
    DefusedET = None
    DefusedXmlException = ()


MAX_SVG_SIZE_BYTES = 100 * 1024  # 100 KB UTF-8 encoded limit
MAX_SVG_ELEMENTS = 1000
MAX_SVG_DEPTH = 20

SVG_NAMESPACE = 'http://www.w3.org/2000/svg'
ALLOWED_NAMESPACES = frozenset({'', SVG_NAMESPACE})

ALLOWED_ELEMENTS = frozenset({
    'svg',
    'path',
    'g',
    'line',
    'polyline',
    'polygon',
    'rect',
    'circle',
    'ellipse',
})
ALLOWED_CHILD_ELEMENTS = ALLOWED_ELEMENTS - {'svg'}

SVG_ONLY_ATTRIBUTES = frozenset({'viewBox', 'preserveAspectRatio', 'version'})
ALLOWED_ATTRIBUTES = frozenset({
    'viewBox',
    'width',
    'height',
    'preserveAspectRatio',
    'version',
    'd',
    'points',
    'fill',
    'fill-opacity',
    'fill-rule',
    'stroke',
    'stroke-width',
    'stroke-linecap',
    'stroke-linejoin',
    'stroke-opacity',
    'stroke-miterlimit',
    'stroke-dasharray',
    'stroke-dashoffset',
    'opacity',
    'x',
    'y',
    'x1',
    'y1',
    'x2',
    'y2',
    'cx',
    'cy',
    'r',
    'rx',
    'ry',
    'transform',
})

# ASCII control chars excluding tab (\x09), LF (\x0a), CR (\x0d).
_CONTROL_CHAR_RE = re.compile(r'[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]')
_WHITESPACE_RE = re.compile(r'\s+')

_DANGEROUS_VALUE_SUBSTRINGS = (
    'javascript:',
    'vbscript:',
    'data:',
    'url(',
    'expression(',
    '@import',
)

_NUMBER = r'[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?'
_NONNEG = r'(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?'

_VIEWBOX_RE = re.compile(rf'^{_NUMBER}(?:[\s,]+{_NUMBER}){{3}}$')
_DIM_NONNEG_RE = re.compile(rf'^{_NONNEG}(?:px|pt|em|rem|%|mm|cm|in)?$')
_COORD_SIGNED_RE = re.compile(rf'^{_NUMBER}(?:px|pt|em|rem|%)?$')
_COORD_NONNEG_RE = re.compile(rf'^{_NONNEG}(?:px|pt|em|rem|%)?$')
_PRESERVE_ASPECT_RE = re.compile(
    r'^(?:none|x(?:Min|Mid|Max)Y(?:Min|Mid|Max)(?:\s+(?:meet|slice))?)$'
)
_VERSION_RE = re.compile(r'^(?:1\.0|1\.1|2\.0)$')
_PATH_D_RE = re.compile(r'^[MmLlHhVvCcSsQqTtAaZz0-9.,+\-eE\s]+$')
_POINTS_RE = re.compile(r'^[0-9.,+\-eE\s]+$')
_HEX_COLOR_RE = re.compile(r'^#(?:[0-9a-fA-F]{3}|[0-9a-fA-F]{4}|[0-9a-fA-F]{6}|[0-9a-fA-F]{8})$')
_FUNC_COLOR_RE = re.compile(r'^(?:rgb|rgba|hsl|hsla)\(\s*[0-9.%\s,/]+\)$', re.IGNORECASE)
_NAMED_COLOR_RE = re.compile(r'^[a-zA-Z]{3,25}$')
_NUMBER_ONLY_RE = re.compile(rf'^{_NUMBER}$')
_PERCENT_ONLY_RE = re.compile(rf'^{_NUMBER}%$')
_DASHARRAY_RE = re.compile(r'^[0-9.,%\s]+$')
_TRANSFORM_FN_RE = re.compile(
    rf'(?:translate|scale|rotate|skewX|skewY|matrix)\(\s*{_NUMBER}(?:[\s,]+{_NUMBER}){{0,5}}\s*\)'
)

_FILL_STROKE_KEYWORDS = frozenset({'none', 'transparent', 'currentcolor'})
_FILL_RULES = frozenset({'nonzero', 'evenodd'})
_LINE_CAPS = frozenset({'butt', 'round', 'square'})
_LINE_JOINS = frozenset({'miter', 'round', 'bevel', 'arcs', 'miter-clip'})

_SIGNED_COORD_ATTRS = frozenset({'x', 'y', 'x1', 'y1', 'x2', 'y2', 'cx', 'cy', 'stroke-dashoffset'})
_NONNEG_COORD_ATTRS = frozenset({'r', 'rx', 'ry', 'stroke-width', 'stroke-miterlimit'})
_OPACITY_ATTRS = frozenset({'opacity', 'fill-opacity', 'stroke-opacity'})


def _reject_handler(message: str):
    def _handler(*_args, **_kwargs):
        raise ValueError(message)
    return _handler


def _parse_with_defusedxml(raw_svg: str) -> ET.Element:
    """Parse XML with defusedxml and reject processing instructions and CDATA."""
    parser = DefusedET.DefusedXMLParser(
        forbid_dtd=True,
        forbid_entities=True,
        forbid_external=True,
    )
    if hasattr(parser.parser, 'SetParamEntityParsing'):
        parser.parser.SetParamEntityParsing(expat.XML_PARAM_ENTITY_PARSING_NEVER)
    parser.parser.ProcessingInstructionHandler = _reject_handler(
        'XML processing instructions are not allowed.'
    )
    parser.parser.StartCdataSectionHandler = _reject_handler(
        'XML CDATA sections are not allowed.'
    )
    parser.feed(raw_svg.encode('utf-8'))
    return parser.close()


def _parse_with_stdlib_expat(raw_svg: str) -> ET.Element:
    """Pure-stdlib expat parser hardened against DTDs, entities, PIs, and CDATA."""
    tree_builder = ET.TreeBuilder()
    parser = expat.ParserCreate(namespace_separator=' ')

    if hasattr(parser, 'SetParamEntityParsing'):
        parser.SetParamEntityParsing(expat.XML_PARAM_ENTITY_PARSING_NEVER)

    parser.StartDoctypeDeclHandler = _reject_handler('XML DOCTYPE declarations are not allowed.')
    parser.EntityDeclHandler = _reject_handler('XML entity declarations are not allowed.')
    parser.UnparsedEntityDeclHandler = _reject_handler('XML entity declarations are not allowed.')
    parser.ExternalEntityRefHandler = _reject_handler('External XML entities are not allowed.')
    parser.NotationDeclHandler = _reject_handler('XML notation declarations are not allowed.')
    parser.ProcessingInstructionHandler = _reject_handler('XML processing instructions are not allowed.')
    parser.StartCdataSectionHandler = _reject_handler('XML CDATA sections are not allowed.')

    def _to_clark_name(name: str) -> str:
        if ' ' in name:
            ns, local = name.rsplit(' ', 1)
            return f'{{{ns}}}{local}'
        return name

    def _start(name: str, attrs: dict) -> None:
        tree_builder.start(
            _to_clark_name(name),
            {_to_clark_name(k): v for k, v in attrs.items()},
        )

    def _end(name: str) -> None:
        tree_builder.end(_to_clark_name(name))

    parser.StartElementHandler = _start
    parser.EndElementHandler = _end
    parser.CharacterDataHandler = tree_builder.data
    parser.Parse(raw_svg.encode('utf-8'), True)
    return tree_builder.close()


def _parse_svg_xml(raw_svg: str) -> ET.Element:
    """Safely parse SVG XML using defusedxml when available, or hardened expat."""
    parse_errors = (ET.ParseError, expat.ExpatError)
    if DefusedXmlException:
        parse_errors = parse_errors + (DefusedXmlException,)

    try:
        if DefusedET is not None:
            return _parse_with_defusedxml(raw_svg)
        return _parse_with_stdlib_expat(raw_svg)
    except ValueError:
        raise
    except parse_errors as exc:
        raise ValueError('Invalid or unsafe SVG XML.') from exc


def _split_qname(tag: str) -> tuple[str, str]:
    """Split '{namespace}local' into (namespace, local)."""
    if tag.startswith('{'):
        end = tag.find('}')
        if end == -1:
            raise ValueError('Malformed XML namespace in SVG.')
        return tag[1:end], tag[end + 1:]
    return '', tag


def _validate_color(value: str, attr_name: str) -> None:
    lowered = value.lower()
    if lowered in _FILL_STROKE_KEYWORDS:
        return
    if _HEX_COLOR_RE.match(value):
        return
    if _FUNC_COLOR_RE.match(value):
        return
    if _NAMED_COLOR_RE.match(value):
        return
    raise ValueError(f'Invalid {attr_name!r} color value.')


def _validate_opacity(value: str, attr_name: str) -> None:
    if _PERCENT_ONLY_RE.match(value):
        pct = float(value[:-1])
        if math.isfinite(pct) and 0.0 <= pct <= 100.0:
            return
        raise ValueError(f'Invalid {attr_name!r} percentage.')
    if _NUMBER_ONLY_RE.match(value):
        num = float(value)
        if math.isfinite(num) and 0.0 <= num <= 1.0:
            return
    raise ValueError(f'Invalid {attr_name!r} opacity value.')


def _validate_transform(value: str) -> None:
    pos = 0
    length = len(value)
    matched_any = False

    while pos < length:
        if matched_any:
            while pos < length and (value[pos].isspace() or value[pos] == ','):
                pos += 1
        else:
            while pos < length and value[pos].isspace():
                pos += 1
        if pos >= length:
            break
        match = _TRANSFORM_FN_RE.match(value, pos)
        if match is None:
            raise ValueError("Invalid 'transform' attribute value.")
        matched_any = True
        pos = match.end()

    if not matched_any:
        raise ValueError("Invalid 'transform' attribute value.")


def _validate_attribute_value(attr_name: str, raw_value: str) -> str:
    if not isinstance(raw_value, str):
        raise ValueError(f'Invalid attribute value for {attr_name!r}.')
    if _CONTROL_CHAR_RE.search(raw_value) or '<' in raw_value or '>' in raw_value:
        raise ValueError(f'Disallowed characters in attribute {attr_name!r}.')

    value = raw_value.strip()
    if not value:
        raise ValueError(f'Attribute {attr_name!r} must not be empty.')

    normalized = _WHITESPACE_RE.sub('', value).lower()
    for bad in _DANGEROUS_VALUE_SUBSTRINGS:
        if bad in normalized:
            raise ValueError(f'Unsafe URI or script pattern in attribute {attr_name!r}.')

    if attr_name == 'viewBox':
        if not _VIEWBOX_RE.match(value):
            raise ValueError("Invalid 'viewBox' attribute.")
    elif attr_name in ('width', 'height'):
        if not _DIM_NONNEG_RE.match(value):
            raise ValueError(f'Invalid {attr_name!r} dimension.')
    elif attr_name == 'preserveAspectRatio':
        if not _PRESERVE_ASPECT_RE.match(value):
            raise ValueError("Invalid 'preserveAspectRatio' attribute.")
    elif attr_name == 'version':
        if not _VERSION_RE.match(value):
            raise ValueError("Invalid 'version' attribute.")
    elif attr_name == 'd':
        if not _PATH_D_RE.match(value):
            raise ValueError("Invalid SVG path 'd' data.")
    elif attr_name == 'points':
        if not _POINTS_RE.match(value):
            raise ValueError("Invalid SVG 'points' data.")
    elif attr_name in ('fill', 'stroke'):
        _validate_color(value, attr_name)
    elif attr_name in _OPACITY_ATTRS:
        _validate_opacity(value, attr_name)
    elif attr_name == 'fill-rule':
        if value.lower() not in _FILL_RULES:
            raise ValueError("Invalid 'fill-rule' attribute.")
    elif attr_name == 'stroke-linecap':
        if value.lower() not in _LINE_CAPS:
            raise ValueError("Invalid 'stroke-linecap' attribute.")
    elif attr_name == 'stroke-linejoin':
        if value.lower() not in _LINE_JOINS:
            raise ValueError("Invalid 'stroke-linejoin' attribute.")
    elif attr_name == 'stroke-dasharray':
        if value.lower() != 'none' and not _DASHARRAY_RE.match(value):
            raise ValueError("Invalid 'stroke-dasharray' attribute.")
    elif attr_name in _SIGNED_COORD_ATTRS:
        if not _COORD_SIGNED_RE.match(value):
            raise ValueError(f'Invalid coordinate in attribute {attr_name!r}.')
    elif attr_name in _NONNEG_COORD_ATTRS:
        if not _COORD_NONNEG_RE.match(value):
            raise ValueError(f'Invalid numeric value in attribute {attr_name!r}.')
    elif attr_name == 'transform':
        _validate_transform(value)
    else:  # pragma: no cover - guarded by ALLOWED_ATTRIBUTES check
        raise ValueError(f'Disallowed SVG attribute {attr_name!r}.')

    return value


def _sanitize_element(
    elem: ET.Element,
    *,
    is_root: bool,
    depth: int,
    state: dict,
) -> ET.Element:
    if depth > MAX_SVG_DEPTH:
        raise ValueError(f'SVG nesting depth exceeds maximum of {MAX_SVG_DEPTH}.')

    state['count'] += 1
    if state['count'] > MAX_SVG_ELEMENTS:
        raise ValueError(f'SVG element count exceeds maximum of {MAX_SVG_ELEMENTS}.')

    ns, local = _split_qname(elem.tag)
    if ns not in ALLOWED_NAMESPACES:
        raise ValueError(f'Disallowed XML namespace {ns!r}.')

    if is_root:
        if local != 'svg':
            raise ValueError('Root element must be <svg>.')
    elif local not in ALLOWED_CHILD_ELEMENTS:
        raise ValueError(f'Disallowed SVG element <{local}>.')

    if elem.text and elem.text.strip():
        raise ValueError(f'Unexpected text content inside <{local}>.')
    if elem.tail and elem.tail.strip():
        raise ValueError(f'Unexpected trailing text content after <{local}>.')

    clean_attrib: dict[str, str] = {}
    if is_root:
        clean_attrib['xmlns'] = SVG_NAMESPACE

    for attr_name, attr_val in elem.attrib.items():
        if '{' in attr_name or ':' in attr_name:
            raise ValueError(f'Disallowed namespaced attribute {attr_name!r}.')
        if attr_name.lower().startswith('on'):
            raise ValueError(f'Disallowed event handler attribute {attr_name!r}.')
        if attr_name not in ALLOWED_ATTRIBUTES:
            raise ValueError(f'Disallowed SVG attribute {attr_name!r}.')
        if not is_root and attr_name in SVG_ONLY_ATTRIBUTES:
            raise ValueError(f'Attribute {attr_name!r} is only allowed on root <svg>.')
        clean_attrib[attr_name] = _validate_attribute_value(attr_name, attr_val)

    clean_elem = ET.Element(local, clean_attrib)
    for child in elem:
        # ElementTree represents XML comments as nodes with callable tags; skip them.
        if callable(child.tag):
            if child.tail and child.tail.strip():
                raise ValueError('Unexpected text content after XML comment.')
            continue
        clean_child = _sanitize_element(
            child,
            is_root=False,
            depth=depth + 1,
            state=state,
        )
        clean_elem.append(clean_child)

    return clean_elem


def sanitize_signature_svg(svg_content: str, *, max_bytes: int = MAX_SVG_SIZE_BYTES) -> str:
    """
    Validate and sanitize a submitted SVG signature using a strict allowlist.

    Rejects malformed XML, XXE/DTD/entity expansion/PI/CDATA constructs,
    disallowed elements or attributes, event handlers, dangerous URI schemes,
    and oversized payloads with ``ValueError``. Returns a cleanly re-serialized
    ``<svg ...>...</svg>`` string.
    """
    if not isinstance(svg_content, str):
        raise ValueError('SVG signature must be a string.')

    stripped = svg_content.strip()
    if not stripped:
        raise ValueError('SVG signature cannot be empty.')

    if _CONTROL_CHAR_RE.search(stripped):
        raise ValueError('SVG signature contains disallowed control characters.')

    if len(stripped.encode('utf-8')) > max_bytes:
        raise ValueError(f'SVG signature exceeds maximum allowed size of {max_bytes} bytes.')

    parsed_root = _parse_svg_xml(stripped)
    clean_root = _sanitize_element(
        parsed_root,
        is_root=True,
        depth=1,
        state={'count': 0},
    )
    return ET.tostring(clean_root, encoding='unicode', method='xml')
