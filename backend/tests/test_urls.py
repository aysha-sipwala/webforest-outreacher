import pytest

from app.services.urls import (
    InvalidUrl,
    absolute_url,
    host_of,
    is_local_or_ip,
    is_public_address,
    is_tracking,
    normalise_url,
    page_key,
    unquote_path,
)


@pytest.mark.parametrize(
    ("text", "domain", "host"),
    [
        ("acme.ae", "acme.ae", "acme.ae"),
        ("  HTTPS://WWW.Acme.AE/  ", "acme.ae", "www.acme.ae"),
        ("http://acme.ae/services/implants?utm_source=x#top", "acme.ae", "acme.ae"),
        ("www.acme.ae/about", "acme.ae", "www.acme.ae"),
        ("acme.ae.", "acme.ae", "acme.ae"),
        ("//acme.ae", "acme.ae", "acme.ae"),
        ("blog.acme.co.uk", "blog.acme.co.uk", "blog.acme.co.uk"),
        ("https://Zürich-Zahnarzt.ch", "xn--zrich-zahnarzt-gsb.ch", "xn--zrich-zahnarzt-gsb.ch"),
        ("xn--zrich-zahnarzt-gsb.ch", "xn--zrich-zahnarzt-gsb.ch", "xn--zrich-zahnarzt-gsb.ch"),
    ],
)
def test_normalise(text, domain, host):
    site = normalise_url(text)
    assert (site.domain, site.host) == (domain, host)


def test_only_an_unusual_port_is_kept():
    assert normalise_url("https://acme.ae:443/x").port is None
    assert normalise_url("acme.ae:8080").homepage("http", "acme.ae") == "http://acme.ae:8080/"


@pytest.mark.parametrize(
    "text",
    ["", "   ", "acme", "localhost", "http://127.0.0.1", "10.0.0.5", "http://[::1]/",
     "192.168.1", "ftp://acme.ae", "javascript://alert(1)", "mailto:a@acme.ae",
     "info@acme.ae", "http://user:pw@acme.ae", "acme .ae", "http://acme.ae:99999",
     "a" * 3000 + ".com", "linkedin.com/in/x", "www.facebook.com", "instagram.com", "fb.me/abc"],
)
def test_invalid_addresses(text):
    with pytest.raises(InvalidUrl):
        normalise_url(text)


@pytest.mark.parametrize(
    ("href", "expected"),
    [
        ("team", "https://acme.ae/en/team"),
        ("/team#x", "https://acme.ae/team"),
        ("?page_id=2&utm_medium=a&fbclid=b", "https://acme.ae/en/about?page_id=2"),
        ("//WWW.acme.ae/x", "https://www.acme.ae/x"),
        ("mailto:a@acme.ae", None),
        ("tel:123", None),
        ("javascript:void(0)", None),
        ("#top", None),
        ("", None),
        ("http://[broken", None),
        ("http://acme.ae:abc/", None),
    ],
)
def test_absolute_url(href, expected):
    assert absolute_url("https://acme.ae/en/about", href) == expected


def test_page_key():
    same = ["https://acme.ae/about", "http://www.acme.ae/about/", "https://acme.ae/about/index.php"]
    assert len({page_key(url) for url in same}) == 1
    assert page_key("https://acme.ae/?p=1") != page_key("https://acme.ae/?p=2")


@pytest.mark.parametrize(
    ("href", "path"),
    [
        ("https://acme.ae/x/../private", "/private"),
        ("https://acme.ae/./a/./b", "/a/b"),
        ("https://acme.ae/x/%2e%2E/private", "/private"),
        ("https://acme.ae/x/.%2e/private", "/private"),
        ("https://acme.ae/x\\..\\private", "/private"),
        ("\\private", "/private"),
        ("https:\\\\acme.ae\\private", "/private"),
        ("\\a\\b?path=c\\d", "/a/b?path=c\\d"),
        ("//acme.ae/../../private", "/private"),
        ("https://acme.ae/a/b/..", "/a/"),
        ("https://acme.ae/a/.", "/a/"),
        ("https://acme.ae/a//b/", "/a//b/"),
        ("https://acme.ae/.well-known/x..y", "/.well-known/x..y"),
        ("https://acme.ae/p?next=/a/../b", "/p?next=/a/../b"),
    ],
)
def test_dot_segments_are_resolved(href, path):
    assert absolute_url("https://acme.ae/", href) == "https://acme.ae" + path


@pytest.mark.parametrize(
    "host",
    ["localhost", "LOCALHOST.", "a.localhost", "printer.local", "db.internal", "router",
     "127.0.0.1", "10.1.2.3", "172.16.0.1", "192.168.0.1", "169.254.169.254", "0.0.0.0",
     "8.8.8.8", "127.1", "2130706433", "0x7f000001", "0x7f.0.0.0x1", "::1", "fe80::1", "fd00::1",
     "127%2e0%2e0%2e1", ""],
)
def test_local_and_ip_hosts(host):
    assert is_local_or_ip(host)


@pytest.mark.parametrize(
    "host", ["acme.ae", "www.acme.co.uk", "10.acme.ae", "localhost.acme.com", "internal.ch"]
)
def test_ordinary_hosts(host):
    assert not is_local_or_ip(host)


def test_ipv6_addresses_keep_their_brackets():
    url = absolute_url("https://acme.ae/", "http://[::1]:8000/x")
    assert url == "http://[::1]:8000/x" and host_of(url) == "::1"


def test_public_addresses():
    assert all(is_public_address(a) for a in ["8.8.8.8", "2606:4700::1111"])
    private = ["127.0.0.1", "fe80::1%3", "192.0.2.1", "4000::1"]
    assert not any(is_public_address(a) for a in private)


@pytest.mark.parametrize(
    "parameter",
    ["utm_source=x", "UTM_Medium=y", "utm%5Fsource=x", "%75tm_campaign=z", "utm_anything", "fbclid=1",
     "FBCLID=1", "gclid=1", "msclkid=1", "mc_cid=1", "mc_eid=1", "_hsenc=1", "_hsmi=1", "igshid=1",
     "srsltid=1", "_gl=1*abc*", "hsa_acc=1", "yclid=1", "mkt_tok=1", "twclid=1", "ttclid=1",
     "li_fat_id=1", "vero_id=1",
     "_ga=2.1.3", "gbraid=1"],
)
def test_tracking_parameters(parameter):
    assert is_tracking(parameter)
    assert absolute_url("https://acme.ae/", f"/about?{parameter}") == "https://acme.ae/about"


@pytest.mark.parametrize(
    "parameter", ["id=3", "page=2", "p=9", "preference=1", "refid=4", "reference=7", "utmx=1",
                  "ref=newsletter", "REF=x", "ref",
                  "source=utm_source", "q=ref", "lang=en", "gl=1", "ga=2"],
)
def test_other_parameters_are_kept(parameter):
    assert not is_tracking(parameter)
    assert absolute_url("https://acme.ae/", f"/about?{parameter}") == (
        f"https://acme.ae/about?{parameter}"
    )


def test_a_page_with_real_and_tracking_parameters_keeps_only_the_real_ones():
    url = absolute_url("https://acme.ae/", "/list?b=2&UTM%5FSource=x&a=1&_hsenc=p&ref=n")
    assert url == "https://acme.ae/list?b=2&a=1&ref=n"  # order as written; the key sorts it


@pytest.mark.parametrize(
    ("one", "other"),
    [("/l?a=1&b=2", "/l?b=2&a=1"), ("/l?a=1&a=2", "/l?a=2&a=1"), ("/l?x&y=1", "/l?y=1&x"),
     ("/l?a=1&&b=2", "/l?b=2&a=1")],
)
def test_the_order_of_parameters_does_not_make_a_new_page(one, other):
    assert page_key(f"https://acme.ae{one}") == page_key(f"https://acme.ae{other}")


def test_different_values_are_different_pages():
    assert page_key("https://acme.ae/l?a=1&b=2") != page_key("https://acme.ae/l?a=1&b=3")


@pytest.mark.parametrize(
    "href",
    ["{{ item.url }}", "{{url}}", "/p/{{ id }}", "<%= url %>", "/<% x %>", "${link}", "/a/${id}",
     "{% url 'x' %}", "%7B%7B%20item.url%20%7D%7D", "/%24%7Blink%7D", "%3C%25%3D%20url%20%25%3E",
     "?next={{ next }}", "https://acme.ae/{{ slug }}"],
)
def test_unfilled_template_links_are_not_addresses(href):
    assert absolute_url("https://acme.ae/", href) is None


@pytest.mark.parametrize("href", ["/curly%7Bbrace", "/a{b}", "/cost-$5", "/<b>", "/100%25"])
def test_single_braces_and_symbols_are_still_addresses(href):
    assert absolute_url("https://acme.ae/", href)


@pytest.mark.parametrize(
    ("text", "decoded"),
    [("/%C3%BCber-uns", "/über-uns"), ("/%FCber-uns", "/über-uns"), ("/%E9quipe", "/équipe"),
     ("/plain", "/plain"), ("/%FF%FE", "/ÿþ")],
)
def test_percent_decoding_falls_back_to_latin_1(text, decoded):
    assert unquote_path(text) == decoded
