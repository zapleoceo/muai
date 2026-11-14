package my.veranda.office;

import java.util.concurrent.*;
import java.util.concurrent.atomic.*;

public final class SnapshotGateTest {
    private static void check(boolean condition, String message) {
        if (!condition) throw new AssertionError(message);
    }
    public static void main(String[] args) throws Exception {
        SnapshotGate gate = new SnapshotGate();
        AtomicReference<String> visible = new AtomicReference<>("private");
        long refresh = gate.start();
        gate.invalidate(() -> visible.set("signed out"));
        check(!gate.publish(refresh, () -> visible.set("stale private")), "stale GET published");
        check(visible.get().equals("signed out"), "logout cache restored");
        long before401 = gate.start();
        gate.invalidate(() -> visible.set("expired"));
        check(!gate.publish(before401, () -> visible.set("old private")), "401 did not revoke pending GET");
        check(visible.get().equals("expired"), "401 data remained");

        ExecutorService threads = Executors.newFixedThreadPool(2);
        CountDownLatch reading = new CountDownLatch(1);
        CountDownLatch allowPublication = new CountDownLatch(1);
        try {
            Future<?> renderer = threads.submit(() -> gate.read(() -> {
                reading.countDown();
                try {
                    check(allowPublication.await(5, TimeUnit.SECONDS), "render test timeout");
                } catch (InterruptedException error) { throw new AssertionError(error); }
                visible.set("private old snapshot");
            }));
            check(reading.await(5, TimeUnit.SECONDS), "render did not start");
            Future<?> logout = threads.submit(() -> gate.invalidate(() -> visible.set("signed out")));
            Thread.sleep(50);
            check(!logout.isDone(), "logout failed to serialize with render");
            allowPublication.countDown();
            renderer.get(5, TimeUnit.SECONDS);
            logout.get(5, TimeUnit.SECONDS);
            check(visible.get().equals("signed out"), "old render won after logout");
        } finally { allowPublication.countDown(); threads.shutdownNow(); }
        System.out.println("PASS: stale GET, POST-401 invalidation, render/logout serialization");
    }
}
