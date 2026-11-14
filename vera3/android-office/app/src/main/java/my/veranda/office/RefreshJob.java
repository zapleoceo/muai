package my.veranda.office;

import android.app.job.*;
import android.content.ComponentName;
import android.content.Context;

public final class RefreshJob extends JobService {
    static void schedule(Context context) {
        JobScheduler scheduler = context.getSystemService(JobScheduler.class);
        scheduler.schedule(new JobInfo.Builder(1, new ComponentName(context, RefreshJob.class))
            .setRequiredNetworkType(JobInfo.NETWORK_TYPE_ANY).build());
    }
    @Override public boolean onStartJob(JobParameters params) {
        new Thread(() -> {
            OfficeWidget.refresh(getApplicationContext());
            jobFinished(params, false);
        }).start();
        return true;
    }
    @Override public boolean onStopJob(JobParameters params) {
        return false;
    }
}
