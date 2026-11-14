package my.veranda.office;

/** Serializes cache invalidation with widget publication, not only cache writes. */
final class SnapshotGate {
    private long epoch;
    synchronized long start() { return epoch; }
    synchronized void invalidate(Runnable clearAndPublish) {
        epoch++;
        clearAndPublish.run();
    }
    synchronized boolean publish(long expectedEpoch, Runnable writeAndPublish) {
        if (epoch != expectedEpoch) return false;
        writeAndPublish.run();
        return true;
    }
    synchronized void read(Runnable publishSnapshot) { publishSnapshot.run(); }
}
