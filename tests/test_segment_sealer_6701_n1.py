"""Projekt 39 N1: the stream encryptor writes the same container as the
whole-object path, piece by piece, and iter_decrypt reads it back."""
import secrets

import pytest

from storage import encryption as E

SEG = E.SEGMENT_SIZE


@pytest.mark.parametrize("size", [0, 1, SEG - 1, SEG, SEG + 1, 3 * SEG, 3 * SEG + 17])
@pytest.mark.parametrize("piece", [1, 1000, SEG, 3 * SEG + 100])
def test_streamed_container_decrypts_to_the_input(tmp_path, size, piece):
    if piece == 1 and size > SEG + 1:
        pytest.skip("byte by byte only for the small sizes")
    data = secrets.token_bytes(size)
    dek = secrets.token_bytes(E.DEK_SIZE)
    s = E.SegmentSealer(dek, object_key="enc_k", tenant="t", kid="test:local")
    out = bytearray(s.header)
    for i in range(0, len(data), piece):
        out += s.update(data[i:i + piece])
    out += s.finish()
    assert s.plain_size == size
    f = tmp_path / "c"
    f.write_bytes(bytes(out))
    head = E.parse_header(bytes(out[:300]))
    assert E.plain_size_for(len(out), head) == size
    assert E.decrypt_all(f, dek, object_key="enc_k", tenant="t") == data


def test_length_matches_the_whole_object_path():
    dek = secrets.token_bytes(E.DEK_SIZE)
    for size in (0, SEG, 2 * SEG + 5):
        data = b"a" * size
        whole = E.encrypt_bytes(data, dek, object_key="k", tenant="t", kid="x")
        s = E.SegmentSealer(dek, object_key="k", tenant="t", kid="x")
        streamed = s.header + s.update(data[:7]) + s.update(data[7:]) + s.finish()
        assert len(streamed) == len(whole)


def test_truncated_stream_does_not_decrypt(tmp_path):
    """Without finish() the last segment carries no last flag: never a valid file."""
    dek = secrets.token_bytes(E.DEK_SIZE)
    s = E.SegmentSealer(dek, object_key="k", tenant="t", kid="x")
    out = s.header + s.update(b"z" * (2 * SEG + 3))  # two segments sealed, rest buffered
    f = tmp_path / "c"
    f.write_bytes(out)
    with pytest.raises(E.IntegrityError):
        E.decrypt_all(f, dek, object_key="k", tenant="t")


def test_finish_twice_and_update_after_finish_refused():
    s = E.SegmentSealer(secrets.token_bytes(E.DEK_SIZE), object_key="k", tenant="t", kid="x")
    s.finish()
    with pytest.raises(E.EncryptionError):
        s.finish()
    with pytest.raises(E.EncryptionError):
        s.update(b"x")
