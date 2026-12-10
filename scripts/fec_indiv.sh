#!/bin/bash
set -o pipefail
# Stream the itcont.txt member of a cycle's indivYY.zip (FEC bulk data) and keep California rows only.
# itcont.txt is the zip's first member; fec_sizes.txt lines are "YYYY BYTES": the end of that member's
# compressed data, read from the zip's central directory, so only that member is downloaded.
# Usage (in the output directory): fec_indiv.sh 2026
y=$1; s=${y:2:2}; n=$(grep "^$y " "$(dirname "$0")/fec_sizes.txt" | cut -d' ' -f2)
url="https://cg-519a459a-0ea3-42c2-b7bc-fa1143481f74.s3-us-gov-west-1.amazonaws.com/bulk-downloads/$y/indiv$s.zip"
curl -s --retry 5 -r 0-$((n-1)) "$url" | python3 "$(dirname "$0")/zipstream.py" | LC_ALL=C awk -F'|' '$10=="CA"' > indiv_ca_$y.txt.part && mv indiv_ca_$y.txt.part indiv_ca_$y.txt
echo "$y done $(wc -l < indiv_ca_$y.txt)" >> indiv.log
