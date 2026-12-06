import gc

import gevent.testing as greentest
import gevent
import gevent.timeout
from gevent.hub import get_hub


SHOULD_EXPIRE = 0.01
if not greentest.RUNNING_ON_CI:
    SHOULD_NOT_EXPIRE = SHOULD_EXPIRE * 2.0
else:
    SHOULD_NOT_EXPIRE = SHOULD_EXPIRE * 20.0


class TestDirectRaise(greentest.TestCase):
    switch_expected = False

    def test_direct_raise_class(self):
        try:
            raise gevent.Timeout
        except gevent.Timeout as t:
            assert not t.pending, repr(t)

    def test_direct_raise_instance(self):
        timeout = gevent.Timeout()
        try:
            raise timeout
        except gevent.Timeout as t:
            assert timeout is t, (timeout, t)
            assert not t.pending, repr(t)


class Test(greentest.TestCase):

    def _test(self, timeout, close):
        try:
            get_hub().switch()
            self.fail('Must raise Timeout')
        except gevent.Timeout as ex:
            if ex is not timeout:
                raise
            if close:
                ex.close()
            return ex

    def _check_expires(self, timeout):
        timeout.start()
        self._test(timeout, False)
        # Restart
        timeout.start()
        return self._test(timeout, True)

    def test_expires(self):
        timeout = gevent.Timeout(SHOULD_EXPIRE)
        self._check_expires(timeout)

    def test_expires_false(self):
        # A False exception value only matters to a
        # context manager
        timeout = gevent.Timeout(SHOULD_EXPIRE, False)
        self._check_expires(timeout)

    def test_expires_str(self):
        # str values are accepted but not documented; they change
        # the message
        timeout = gevent.Timeout(SHOULD_EXPIRE, 'XXX')
        ex = self._check_expires(timeout)
        self.assertTrue(str(ex).endswith('XXX'))

    def assert_type_err(self, ex):
        # PyPy3 uses 'exceptions must derive', everyone else uses "exceptions must be"
        self.assertTrue("exceptions must be" in str(ex) or "exceptions must derive" in str(ex), str(ex))

    def test_expires_non_exception(self):
        timeout = gevent.Timeout(SHOULD_EXPIRE, object())
        timeout.start()
        try:
            get_hub().switch()
            self.fail("Must raise TypeError")
        except TypeError as ex:
            self.assert_type_err(ex)
        timeout.close()

        class OldStyle:
            pass
        timeout = gevent.Timeout(SHOULD_EXPIRE, OldStyle) # Type
        timeout.start()
        try:
            get_hub().switch()
            self.fail("Must raise OldStyle")
        except TypeError as ex:
            self.assert_type_err(ex)
        timeout.close()

        timeout = gevent.Timeout(SHOULD_EXPIRE, OldStyle()) # instance
        timeout.start()
        try:
            get_hub().switch()
            self.fail("Must raise OldStyle")
        except TypeError as ex:
            self.assert_type_err(ex)

        timeout.close()

    def _check_context_manager_expires(self, timeout, raises=True):
        try:
            with timeout:
                get_hub().switch()
        except gevent.Timeout as ex:
            if ex is not timeout:
                raise
            return ex

        if raises:
            self.fail("Must raise Timeout")

    def test_context_manager(self):
        timeout = gevent.Timeout(SHOULD_EXPIRE)
        self._check_context_manager_expires(timeout)

    def test_context_manager_false(self):
        # Suppress the exception
        timeout = gevent.Timeout(SHOULD_EXPIRE, False)
        self._check_context_manager_expires(timeout, raises=False)
        self.assertTrue(str(timeout).endswith('(silent)'), str(timeout))

    def test_context_manager_str(self):
        timeout = gevent.Timeout(SHOULD_EXPIRE, 'XXX')
        ex = self._check_context_manager_expires(timeout)
        self.assertTrue(str(ex).endswith('XXX'), str(ex))

    def test_cancel(self):
        timeout = gevent.Timeout(SHOULD_EXPIRE)
        timeout.start()
        timeout.cancel()
        gevent.sleep(SHOULD_NOT_EXPIRE)
        self.assertFalse(timeout.pending, timeout)
        timeout.close()

    @greentest.ignores_leakcheck
    def test_with_timeout(self):
        with self.assertRaises(gevent.Timeout):
            gevent.with_timeout(SHOULD_EXPIRE, gevent.sleep, SHOULD_NOT_EXPIRE)
        X = object()
        r = gevent.with_timeout(SHOULD_EXPIRE, gevent.sleep, SHOULD_NOT_EXPIRE, timeout_value=X)
        self.assertIs(r, X)
        r = gevent.with_timeout(SHOULD_NOT_EXPIRE, gevent.sleep, SHOULD_EXPIRE, timeout_value=X)
        self.assertIsNone(r)


class TestNativeTimerLifetime(greentest.TestCase):
    # A Timeout owns a native timer only while it is scheduled. Under
    # libuv, a timer that is deallocated without being closed corrupts
    # the loop, and timeouts are routinely dropped without close().
    # https://github.com/gevent/gevent/issues/1805

    def assertNoTimer(self, timeout):
        self.assertFalse(timeout.pending)
        self.assertIs(timeout.timer, gevent.timeout._FakeTimer)

    def test_timer_only_while_scheduled(self):
        timeout = gevent.Timeout(SHOULD_EXPIRE)
        self.assertNoTimer(timeout)

        timeout.start()
        self.assertTrue(timeout.pending)
        timeout.cancel()
        self.assertNoTimer(timeout)

        timeout.start()
        with self.assertRaises(gevent.Timeout) as exc:
            get_hub().switch()
        self.assertIs(exc.exception, timeout)
        self.assertNoTimer(timeout)

        timeout.close()
        with self.assertRaises(AssertionError):
            timeout.start()
        self.assertNoTimer(timeout)

    def test_one_shot_cancel_closes(self):
        # pylint:disable-next=protected-access
        timeout = gevent.Timeout._start_new_or_dummy(SHOULD_NOT_EXPIRE)
        timeout.cancel()
        self.assertNoTimer(timeout)
        with self.assertRaises(AssertionError):
            timeout.start()

    def test_seconds_checked_on_creation(self):
        for seconds in 'abc', b'1', [1], object():
            with self.assertRaises(TypeError):
                gevent.Timeout(seconds)
        from decimal import Decimal
        from fractions import Fraction
        for seconds in 1, 0.5, True, Decimal('0.5'), Fraction(1, 2), -1:
            self.assertEqual(seconds, gevent.Timeout(seconds).seconds)


@greentest.skipUnless(greentest.LIBUV, "Counts the handles of the libuv loop")
class TestLibuvHandles(greentest.TestCase):

    def _count_handles(self):
        # Closing a handle completes on the next iteration of the loop.
        gevent.sleep(0.001)
        gc.collect()
        gevent.sleep(0.001)
        return len(get_hub().loop.debug())

    def test_dropped_timeouts_leave_no_handles(self):
        before = self._count_handles()
        # Few enough to stay well within the time allowed for a test
        # where timers are coarse; every leaked timer is a handle.
        for _ in range(20):
            gevent.Timeout(SHOULD_NOT_EXPIRE)

            timeout = gevent.Timeout(SHOULD_NOT_EXPIRE)
            timeout.start()
            timeout.cancel()

            timeout = gevent.Timeout(0.001)
            timeout.start()
            try:
                get_hub().switch()
            except gevent.Timeout:
                pass
            del timeout
        self.assertEqual(before, self._count_handles())


if __name__ == '__main__':
    greentest.main()
