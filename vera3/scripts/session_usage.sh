#!/usr/bin/env bash
# Токены сессии Claude Code за отрезок времени: готовый список для task_update(run=stop, usage=…).
# Читает только счётчики журнала клиента. Текст переписки не печатает и никуда не отправляет.
#
#   bash session_usage.sh START END ЖУРНАЛ.jsonl [ЖУРНАЛ.jsonl …]
#
# START и END — UTC (started_at из ответа run=start и текущее время), например 2026-12-24T05:28:31Z.
# Начало входит в отрезок, конец нет. Журнал сессии: ~/.claude/projects/<проект>/<сессия>.jsonl,
# её субагентов: ~/.claude/projects/<проект>/<сессия>/subagents/agent-*.jsonl. Субагенты сами не
# добавляются: назови их файлы, если они работали над этой карточкой.
# Ничего не найдено — код 1 и пустой вывод: расход неизвестен, usage не передавай.
set -euo pipefail
[ $# -ge 3 ] || { echo "usage: session_usage.sh START END JOURNAL.jsonl [...]" >&2; exit 2; }

exec perl -MJSON::PP -e '
use strict; use warnings;
sub moment {  # one width, so that strings compare as moments
    my ($at) = @_;
    $at =~ /^(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d)(?:\.(\d{1,9}))?Z$/ or return;
    return $1 . "." . substr(($2 // "") . "0" x 9, 0, 9);
}
my ($from, $to) = map { moment($_) // die "not a UTC time: $_\n" } splice(@ARGV, 0, 2);
$from lt $to or die "START must be before END\n";
my (%earlier, %seen);
for my $path (@ARGV) {
    open(my $journal, "<", $path) or die "cannot read $path: $!\n";
    while (my $line = <$journal>) {
        next unless $line =~ /"type":\s*"assistant"/ && $line =~ /"usage"/;
        # Parsing is slow, so the lines that are surely outside the period are not parsed.
        my @moments = map { moment($_) // () } $line =~ /"timestamp":\s*"([^"]+)"/g;
        next unless grep { $_ lt $to } @moments;
        if (!grep { $_ ge $from } @moments) {
            $earlier{$_} = 1 for $line =~ /"id":\s*"([^"]+)"/g;
            next;
        }
        my $entry = eval { decode_json($line) } or next;  # the last line may be half written
        next unless ($entry->{type} // "") eq "assistant" && ref $entry->{message} eq "HASH";
        my ($id, $model, $usage) = @{$entry->{message}}{qw(id model usage)};
        my $at = moment($entry->{timestamp} // "") // next;
        next unless $id && $model && $model ne "<synthetic>" && ref $usage eq "HASH";
        # One answer is written on several lines. It belongs to the moment of its first line.
        $earlier{$id} = 1 if $at lt $from;
        next if $at lt $from || $at ge $to;
        my $cache = $usage->{cache_read_input_tokens} // 0;
        my @counts = (($usage->{input_tokens} // 0) + ($usage->{cache_creation_input_tokens} // 0) + $cache,
                      $cache, $usage->{output_tokens} // 0);
        my $kept = $seen{$id} //= {model => $model, counts => [0, 0, 0]};
        for (0 .. 2) { $kept->{counts}[$_] = $counts[$_] if $counts[$_] > $kept->{counts}[$_] }
    }
    close($journal);
}
my %sum;
for my $id (grep { !$earlier{$_} } keys %seen) {
    my $row = $sum{$seen{$id}{model}} //= [0, 0, 0, 0];
    $row->[$_] += $seen{$id}{counts}[$_] for 0 .. 2;
    $row->[3]++;
}
%sum or do { print STDERR "no answers of the model in this period\n"; exit 1 };
print "[", join(",", map {
    sprintf(q({"model":"%s","input_tokens":%d,"cache_read_tokens":%d,"output_tokens":%d,"calls":%d,"source":"client_journal"}),
            $_, @{$sum{$_}})
} sort keys %sum), "]\n";
' "$@"
