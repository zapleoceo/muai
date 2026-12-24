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
# Ничего не найдено — код 1. Повреждённая строка или ответ без счётчика — код 3. В обоих случаях вывод пуст:
# расход неизвестен, usage не передавай. Недописанная последняя строка (без перевода строки) не ошибка.
set -euo pipefail
[ $# -ge 3 ] || { echo "usage: session_usage.sh START END JOURNAL.jsonl [...]" >&2; exit 2; }

exec perl -MJSON::PP -e '
use strict; use warnings;
sub moment {  # one width, so that strings compare as moments
    my ($at) = @_;
    $at =~ /^(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d)(?:\.(\d{1,9}))?Z$/ or return;
    return $1 . "." . substr(($2 // "") . "0" x 9, 0, 9);
}
sub unknown {  # only the place, never the text of the journal
    print STDERR "$_[0]: unknown usage, do not report it\n";
    exit 3;
}
sub whole {  # is it one JSON value: strings become S, numbers 0, then brackets fold from the inside
    my ($text) = @_;
    $text =~ s/\\.//gs;
    $text =~ s/"[^"\x00-\x1f]*"/S/g;
    $text =~ s/\b(?:true|false|null)\b|-?\d+(?:\.\d+)?(?:[eE][+-]?\d+)?/0/g;
    $text =~ s/\s+//g;
    1 while $text =~ s/\{(?:S:[S0](?:,S:[S0])*)?\}|\[(?:[S0](?:,[S0])*)?\]/0/g;
    return $text =~ /\A[S0]\z/;
}
my $json = JSON::PP->new->allow_nonref;
my @fields = qw(input_tokens cache_creation_input_tokens cache_read_input_tokens output_tokens);
my ($from, $to) = map { moment($_) // die "not a UTC time: $_\n" } splice(@ARGV, 0, 2);
$from lt $to or die "START must be before END\n";
my (%earlier, %seen, %broken);
for my $path (@ARGV) {
    open(my $journal, "<", $path) or die "cannot read $path: $!\n";
    while (my $line = <$journal>) {
        my $place = "$path line $.";
        next unless $line =~ /\S/;
        if (!whole($line)) {
            last if $line !~ /\n\z/;  # the last line is being written
            unknown("$place is damaged");
        }
        next unless $line =~ /"type":\s*"assistant"/;
        # Parsing is slow, so the lines that are surely outside the period are not parsed.
        my @moments = map { moment($_) // () } $line =~ /"timestamp":\s*"([^"]+)"/g;
        next if @moments && !grep { $_ lt $to } @moments;
        if (@moments && !grep { $_ ge $from } @moments) {
            $earlier{$_} = 1 for $line =~ /"id":\s*"([^"]+)"/g;
            next;
        }
        my $entry = eval { decode_json($line) } // unknown("$place is damaged");
        next unless ref $entry eq "HASH" && ($entry->{type} // "") eq "assistant";
        my ($id, $model, $usage) = ref $entry->{message} eq "HASH" ? @{$entry->{message}}{qw(id model usage)} : ();
        next if ($model // "") eq "<synthetic>";
        my $at = moment($entry->{timestamp} // "") // unknown("$place has no time");
        # One answer is written on several lines. It belongs to the moment of its first line.
        $earlier{$id // ""} = 1 if $at lt $from;
        next if $at lt $from || $at ge $to;
        $id && $model or unknown("$place has no id or model");
        # The client always writes all four counters, a zero too, so an absent one is unknown.
        my @found = map { ref $usage eq "HASH" ? $usage->{$_} : undef } @fields;
        if (grep { !defined || $json->encode($_) !~ /\A\d+\z/ } @found) {
            $broken{$id} //= $place;
            next;
        }
        my ($input, $written, $cache, $output) = @found;
        my @counts = ($input + $written + $cache, $cache, $output);
        my $kept = $seen{$id} //= {model => $model, counts => [0, 0, 0]};
        for (0 .. 2) { $kept->{counts}[$_] = $counts[$_] if $counts[$_] > $kept->{counts}[$_] }
    }
    close($journal);
}
for my $id (grep { !$earlier{$_} } sort keys %broken) { unknown("$broken{$id} has no valid counter") }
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
