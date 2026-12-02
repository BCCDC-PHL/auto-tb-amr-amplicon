import datetime
import json
import logging
import os
import re
import shutil
import subprocess
import uuid

from typing import Iterator, Optional


def find_fastq_dirs(config, check_symlinks_complete=True):
    illumina_run_id_regexes = {
        'miseq': r"\d{6}_M\d{5}_\d+_\d{9}-[A-Z0-9]{5}",
        'nextseq': r"\d{6}_VH\d{5}_\d+_[A-Z0-9]{9}",
        'i100': r"\d{8}_SH\d{5}_\d+_[A-Z0-9]{10}-[A-Z0-9]{3}",
    }

    fastq_by_run_dir = config['fastq_by_run_dir']
    subdirs = os.scandir(fastq_by_run_dir)
    analysis_base_outdir = config['analysis_output_dir']
    for pipeline in config['pipelines']:
        pipeline_minor_version = '.'.join(pipeline['pipeline_version'].split('.')[0:2])
        pipeline_short_name = pipeline['pipeline_name'].split('/')[1].replace('_', '-')
    for subdir in subdirs:
        run_id = subdir.name
        analysis_outdir = os.path.abspath(os.path.join(analysis_base_outdir))
        illumina_run_id_regex_matches = {k: re.match(pattern=v, string=run_id) for k, v in illumina_run_id_regexes.items()}
        if check_symlinks_complete:
            ready_to_analyze = os.path.exists(os.path.join(subdir.path, "symlinks_complete.json"))
        else:
            ready_to_analyze = True
        analysis_not_already_initiated = not os.path.exists(os.path.join(analysis_outdir, run_id))
        not_excluded = run_id not in config['excluded_runs']
        matches_illumina_run_id_format = any(x is not None for x in illumina_run_id_regex_matches.values())
        conditions_checked = {
            "is_directory": subdir.is_dir(),
            "matches_illumina_run_id_format": matches_illumina_run_id_format,
            "ready_to_analyze": ready_to_analyze,
            "analysis_not_already_initiated": analysis_not_already_initiated,
            "not_excluded": not_excluded,
        }
        conditions_met = list(conditions_checked.values())
        pipeline_parameters = {}
        if all(conditions_met):
            logging.info(json.dumps({"event_type": "fastq_directory_found", "sequencing_run_id": run_id, "fastq_directory_path": os.path.abspath(subdir.path)}))
            pipeline_parameters['directory'] = os.path.abspath(subdir.path)
            pipeline_parameters['outdir'] = os.path.join(analysis_outdir,run_id,pipeline_short_name + '-' + pipeline_minor_version + '-output')
            pipeline_parameters['prefix'] = run_id
            yield pipeline_parameters
        else:
            logging.debug(json.dumps({"event_type": "directory_skipped", "fastq_directory_path": os.path.abspath(subdir.path), "conditions_checked": conditions_checked}))
            yield None
    

def scan(config: dict[str, object]) -> Iterator[Optional[dict[str, object]]]:
    """
    Scanning involves looking for all existing runs and storing them to the database,
    then looking for all existing symlinks and storing them to the database.
    At the end of a scan, we should be able to determine which (if any) symlinks need to be created.

    :param config: Application config.
    :type config: dict[str, object]
    :return: A run directory to analyze, or None
    :rtype: Iterator[Optional[dict[str, object]]]
    """
    logging.info(json.dumps({"event_type": "scan_start"}))
    for symlinks_dir in find_fastq_dirs(config):    
        yield symlinks_dir


def analyze_run(config, run):
    """
    Initiate an analysis on one directory of fastq files.
    """
    base_analysis_outdir = config['analysis_output_dir']
    base_analysis_work_dir = config['analysis_work_dir']
    if 'notification_email_addresses' in config:
        notification_email_addresses = config['notification_email_addresses']
    else:
        notification_email_addresses = []
    for pipeline in config['pipelines']:
        pipeline_parameters = pipeline['pipeline_parameters']
        pipeline_short_name = pipeline['pipeline_name'].split('/')[1].replace('_', '-')
        pipeline_minor_version = '.'.join(pipeline['pipeline_version'].split('.')[0:2])
        analysis_timestamp = datetime.datetime.now().strftime('%Y%m%d%H%M%S')
        analysis_run_id = os.path.basename(run['directory'])
        analysis_work_dir = os.path.abspath(os.path.join(base_analysis_work_dir, 'work-' + analysis_run_id + '-' + analysis_timestamp))
        analysis_trace_path = os.path.abspath(os.path.join(base_analysis_outdir, analysis_run_id, pipeline_short_name + '-' + pipeline_minor_version + '-output', analysis_run_id + '_trace.tsv'))
        pipeline_command = [
            'nextflow',
            'run',
            pipeline['pipeline_name'],
            '-r', pipeline['pipeline_version'],
            '-profile', 'conda',
            '--cache', os.path.join(os.path.expanduser('~'), '.conda/envs'),
            '-work-dir', analysis_work_dir,
            '-with-trace', analysis_trace_path,
        ]
        if 'send_notification_emails' in config and config['send_notification_emails']:
            pipeline_command += ['-with-notification', ','.join(notification_email_addresses)]
        for flag, config_value in pipeline_parameters.items():
            if config_value is None:
                value = run[flag]
            else:
                value = config_value
            pipeline_command += ['--' + flag, value]
        analysis_tracking = {"timestamp_analysis_start": datetime.datetime.now().isoformat()}

        logging.info(json.dumps({"event_type": "analysis_started", "sequencing_run_id": analysis_run_id, "pipeline_command": " ".join(pipeline_command)}))
        try:
            os.makedirs(analysis_work_dir)
            subprocess.run(pipeline_command, capture_output=True, check=True, cwd=analysis_work_dir)
            logging.info(json.dumps({"event_type": "analysis_completed", "sequencing_run_id": analysis_run_id, "pipeline_command": " ".join(pipeline_command)}))
            analysis_tracking["timestamp_analysis_complete"] = datetime.datetime.now().isoformat()
            analysis_complete_path = os.path.abspath(os.path.join(base_analysis_outdir, analysis_run_id, pipeline_short_name + '-' + pipeline_minor_version + '-output', 'analysis_complete.json'))
            with open(analysis_complete_path, 'w') as f:
                    json.dump(analysis_tracking, f, indent=2)
                    f.write('\n')
            shutil.rmtree(analysis_work_dir, ignore_errors=True)
            logging.info(json.dumps({"event_type": "analysis_work_dir_deleted", "sequencing_run_id": analysis_run_id, "analysis_work_dir_path": analysis_work_dir}))
        except subprocess.CalledProcessError as e:
            logging.error(json.dumps({"event_type": "analysis_failed", "sequencing_run_id": analysis_run_id, "pipeline_command": " ".join(pipeline_command)}))
        except OSError as e:
            logging.error(json.dumps({"event_type": "delete_analysis_work_dir_failed", "sequencing_run_id": analysis_run_id, "analysis_work_dir_path": analysis_work_dir}))
