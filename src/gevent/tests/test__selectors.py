# Tests for gevent.selectors in its native form, without
# monkey-patching.

import errno
import os

import gevent
from gevent import socket
from gevent import selectors

import gevent.testing as greentest
from gevent.testing import timing

class SelectorTestMixin(object):

    @staticmethod
    def run_selector_once(sel, timeout=3):
        # Run in a background greenlet, leaving the main
        # greenlet free to send data.
        events = sel.select(timeout=timeout)
        for key, mask in events:
            key.data(sel, key.fileobj, mask)
            gevent.sleep()

    unregister_after_send = True

    def read_from_ready_socket_and_reply(self, selector, conn, _events):
        data = conn.recv(100)  # Should be ready
        if data:
            conn.send(data)  # Hope it won't block

        # Must unregister before we close.
        if self.unregister_after_send:
            selector.unregister(conn)
            conn.close()

    def _check_selector(self, sel):
        server, client = socket.socketpair()
        glet = None
        try:
            sel.register(server, selectors.EVENT_READ, self.read_from_ready_socket_and_reply)
            glet = gevent.spawn(self.run_selector_once, sel)
            DATA = b'abcdef'
            client.send(DATA)
            data = client.recv(50) # here is probably where we yield to the event loop
            self.assertEqual(data, DATA)
        finally:
            sel.close()
            server.close()
            client.close()
            if glet is not None:
                glet.join(10)
        self.assertTrue(glet is not None and glet.ready())


class GeventSelectorTest(SelectorTestMixin,
                         greentest.TestCase):

    def test_select_using_socketpair(self):
        # Basic test.
        with selectors.GeventSelector() as sel:
            self._check_selector(sel)

    def test_select_many_sockets(self):
        try:
            AF_UNIX = socket.AF_UNIX
        except AttributeError:
            AF_UNIX = None

        pairs = [socket.socketpair() for _ in range(10)]

        try:
            server_sel = selectors.GeventSelector()
            client_sel = selectors.GeventSelector()
            for i, pair in enumerate(pairs):
                server, client = pair
                server_sel.register(server, selectors.EVENT_READ,
                                    self.read_from_ready_socket_and_reply)
                client_sel.register(client, selectors.EVENT_READ, i)
                # Prime them all to be ready at once.
                data = str(i).encode('ascii')
                client.send(data)

            # Read and reply to all the clients..
            # Everyone should be ready, so we ask not to block.
            # The call to gevent.idle() is there to make sure that
            # all event loop implementations (looking at you, libuv)
            # get a chance to poll for IO. Without it, libuv
            # doesn't find any results here.
            # Not blocking only works for AF_UNIX sockets, though.
            # If we got AF_INET (Windows) the data may need some time to
            # traverse through the layers.
            gevent.idle()
            self.run_selector_once(
                server_sel,
                timeout=-1 if pairs[0][0].family == AF_UNIX else 3)

            found = 0
            for key, _ in client_sel.select(timeout=3):
                expected = str(key.data).encode('ascii')
                data = key.fileobj.recv(50)
                self.assertEqual(data, expected)
                found += 1
            self.assertEqual(found, len(pairs))
        finally:
            server_sel.close()
            client_sel.close()
            for pair in pairs:
                for s in pair:
                    s.close()


@greentest.skipOnWindows("Things like os.close don't work on Windows")
class TestPossibleCrashes(greentest.TestCase):
    """
    Tests for the crashes and unexpected exceptions
    that happen when we try to use or create (depending on
    loop implementation) a IO watcher for a closed/invalid file descriptor.

    See https://github.com/gevent/gevent/issues/2100
    See test__select.py
    """

    def test_closing_object_while_selecting(self):
        sock = socket.socket()
        self.addCleanup(sock.close)
        gevent.spawn(sock.close)

        sel = selectors.GeventSelector()
        sel.register(sock, selectors.EVENT_READ)
        # This call needs to be blocking so we get all the way
        # to having an open, started IO watcher when the
        # socket gets closed.
        with sel:
            sel.select(timeout=timing.SMALLEST_RELIABLE_DELAY)


    def _close_invalid_sock(self, sock):
        # Because we closed the FD already (which raises EBADF when done again), but we
        # still need to take care of the gevent-resources
        try:
            sock.close()
        except OSError:
            pass

    def test_closing_fd_while_selecting(self):
        # using regular os.close will
        # crash under libuv
        from gevent import os

        sock = socket.socket()
        self.addCleanup(self._close_invalid_sock, sock)
        gevent.spawn(os.close, sock.fileno())

        sel = selectors.GeventSelector()
        sel.register(sock, selectors.EVENT_READ)

        with sel:
            sel.select(timeout=timing.SMALLEST_RELIABLE_DELAY)

    def test_closing_fd_before_selecting(self):
        import os
        sock = socket.socket()
        self.addCleanup(self._close_invalid_sock, sock)
        os.close(sock.fileno())

        sel = selectors.GeventSelector()
        with self.assertRaisesRegex(ValueError, 'Invalid file'):
            sel.register(sock, selectors.EVENT_READ)

    def _check_closed_while_registered(self, close, register_fileno=False, select_first=False):
        # Starting the watcher of a registered object whose descriptor
        # was closed made the event loop abort the process: libev
        # asserts in epoll_modify/poll_poll, libuv calls abort() in
        # uv__io_poll. See https://github.com/gevent/gevent/issues/2228
        sock, peer = socket.socketpair()
        self.addCleanup(peer.close)
        self.addCleanup(self._close_invalid_sock, sock)
        live, live_peer = socket.socketpair()
        self.addCleanup(live.close)
        self.addCleanup(live_peer.close)

        sel = selectors.GeventSelector()
        self.addCleanup(sel.close)
        fileobj = sock.fileno() if register_fileno else sock
        sel.register(fileobj, selectors.EVENT_READ)
        sel.register(live, selectors.EVENT_READ)
        if select_first:
            peer.send(b'x')
            self.assertEqual(1, len(sel.select(timeout=timing.LARGE_TICK)))
        close(sock)

        with self.assertRaises(OSError) as exc:
            sel.select(timeout=timing.SMALLEST_RELIABLE_DELAY)
        self.assertEqual(errno.EBADF, exc.exception.errno)
        # Once the closed one is unregistered, the others still work.
        sel.unregister(fileobj)
        live_peer.send(b'x')
        ready = sel.select(timeout=timing.LARGE_TICK)
        self.assertEqual([live], [key.fileobj for key, _ in ready])

    def test_closing_object_before_selecting(self):
        self._check_closed_while_registered(socket.socket.close)

    def test_closing_object_before_selecting_again(self):
        self._check_closed_while_registered(socket.socket.close, select_first=True)

    def test_closing_registered_fileno_before_selecting(self):
        self._check_closed_while_registered(socket.socket.close, register_fileno=True)

    def test_closing_fd_behind_object_before_selecting(self):
        self._check_closed_while_registered(lambda sock: os.close(sock.fileno()))



if __name__ == '__main__':
    greentest.main()
