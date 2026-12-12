"""Read-only verification of a committed release-driven market publication."""
import argparse
import json

from market_signal.release_linkage import verify


if __name__=='__main__':
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('job_id')
    args=parser.parse_args()
    print(json.dumps(verify(args.job_id),ensure_ascii=False,indent=2))
