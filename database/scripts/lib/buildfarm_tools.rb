# frozen_string_literal: true

require 'open3'
require 'csv'

module BuildfarmToolsLib
  class BuildfarmToolsError < RuntimeError; end

  BUILD_REGRESSION_ERROR_NAME = 'build_regression'
  BUILD_REGRESSION_STATIC_PRIORITY = 10

  KNOWN_REASONS = Set.new([
                            'Jenkins channel closing down (Agent disconnected)',
                            'Network error: Failed to clone github repo'
                          ])

  CONSECUTIVE_THRESHOLD = 3
  FLAKY_BUILDS_THRESHOLD = 3
  FLAKY_BUILDS_DEFAULT_RANGE = '20 days'
  WARNING_AGE_CONSTANT = -1

  JOB_PRIORITIES = CSV.read('lib/job_priorities.csv', converters: :numeric).to_h

  def self.build_regressions_today(filter_known: false)
    # Keys: job_name, build_number, build_datetime, failure_reason, last_section
    out = run_command('./sql_run.sh builds_failing_today.sql')
    out.filter! { |e| !KNOWN_REASONS.include? e['failure_reason'] } if filter_known
    out
  end

  def self.known_issues(status: '%%') # Default is all issues. This is not the best approach, but better than none
    # Keys: error_name, job_name, github_issue, status
    if status == 'open'
      run_command("./sql_run.sh get_opened_known_issues.sql")
    elsif status == 'closed'
      run_command("./sql_run.sh get_closed_known_issues.sql")
    else
      run_command("./sql_run.sh get_known_issues.sql", args: [status.upcase])
    end
  end

  def self.error_appearances_in_job(test_name, job_name)
    # Keys: error_name, job_name, build_number, build_datetime, node_name
    run_command('./sql_run.sh error_appearances_in_job.sql', args: [test_name, job_name])
  end

  def self.test_regressions_all(filter_known: false, include_reports: true)
    # Keys: job_name, build_number, error_name, build_datetime, node_name
    out = run_command('./sql_run.sh errors_check_last_build.sql')
    if filter_known
      known_errors = known_issues(status: 'open')
      known_error_names = Set.new(known_errors.map { |e| [e['error_name'], e['job_name']] })
      out.filter! { |e| !known_error_names.include? [e['error_name'], e['job_name']] }
    end
    if include_reports
      out.each do |e|
        reports = test_regression_reported_issues e['error_name'], job_name: e['job_name']
        e['reports'] = reports
      end
    end
    out
  end

  def self.test_regressions_today(filter_known: false, only_consistent: false, group_issues: false, report_regressions: [])
    # Keys: job_name, build_number, error_name, build_datetime, node_name
    out = report_regressions.clone(freeze: false) # Clone because we return a modified version
    out = test_regressions_all(filter_known: filter_known) if out.empty?
    if only_consistent
      out.filter! do |tr|
        age = tr['age'].to_i
        age == WARNING_AGE_CONSTANT ||
          (age >= CONSECUTIVE_THRESHOLD && consecutive_failure?(tr['error_name'], tr['job_name'], tr['build_number']))
      end
      out.sort_by! { |tr| -tr['age'].to_i }
    end
    out.each do |e|
      reports = test_regression_reported_issues e['error_name'], job_name: e['job_name']
      e['reports'] = reports
    end
    if group_issues
      # Group by (job_name, age)
      out = out.group_by { |o| [o['job_name'], o['age']] }.to_a.map { |e| e[1] }
    end
    out
  end

  def self.flaky_test_regressions(filter_known: false, group_issues: false, time_range: FLAKY_BUILDS_DEFAULT_RANGE, report_regressions: [])
    # Keys: job_name, build_number, error_name, build_datetime, node_name, flakiness
    out = []
    today_regressions = report_regressions
    today_regressions = test_regressions_all(filter_known: filter_known) if today_regressions.empty?
    today_regressions.each do |tr|
      age = tr['age'].to_i
      next if age == WARNING_AGE_CONSTANT ||
              (age >= CONSECUTIVE_THRESHOLD && consecutive_failure?(tr['error_name'], tr['job_name'], tr['build_number']))

      tr_flakiness = test_regression_flakiness(tr['error_name'], time_range: time_range)
      if tr_flakiness.nil?
        puts "WARNING: Error parsing flakiness output for '#{tr['error_name']}' in #{tr['job_name']}##{tr['build_number']}"
        next
      end
      if tr_flakiness.any? { |item| item['failure_count'].to_i >= FLAKY_BUILDS_THRESHOLD }
        tr['flakiness'] = tr_flakiness
        out << tr
      end
    end
    out.sort_by! { |e| -e['flakiness'][0]['failure_percentage'].to_f }
    if group_issues
      out = out.group_by { |o| o['flakiness'] }.values
    end
    out
  end

  def self.consecutive_failure?(error_name, job_name, build_number, threshold: CONSECUTIVE_THRESHOLD)
    return false if error_name.to_s.empty? || job_name.to_s.empty? || build_number.to_i <= 0 || threshold.to_i <= 0

    escaped_error = error_name.to_s.gsub("'", "''")
    escaped_job = job_name.to_s.gsub("'", "''")
    builds_sql = <<~SQL
      SELECT build_number
      FROM build_status
      WHERE job_name = '#{escaped_job}'
        AND build_number <= #{build_number.to_i}
        AND (COALESCE(passed, 0) + COALESCE(failures, 0) + COALESCE(skipped, 0)) > 0
      ORDER BY build_number DESC
      LIMIT #{threshold.to_i};
    SQL
    builds_out, _stderr, status = Open3.capture3('sqlite3', '-readonly', '../buildfarmer.db', builds_sql)
    return false unless status.success?

    recent_builds = builds_out.lines.map(&:to_i).select(&:positive?)
    return false if recent_builds.size < threshold

    failures_sql = <<~SQL
      SELECT COUNT(DISTINCT build_number)
      FROM test_failures
      WHERE job_name = '#{escaped_job}'
        AND error_name = '#{escaped_error}'
        AND build_number IN (#{recent_builds.join(',')});
    SQL
    failures_out, _stderr, status = Open3.capture3('sqlite3', '-readonly', '../buildfarmer.db', failures_sql)
    status.success? && failures_out.strip.to_i >= threshold
  end

  def self.test_regression_flakiness(error_name, time_range: FLAKY_BUILDS_DEFAULT_RANGE)
    # Keys: job_name, last_fail, first_fail, build_count, failure_count, failure_percentage
    tr_flakiness = run_command('./sql_run.sh calculate_flakiness_jobs.sql', args:[error_name, time_range])
    tr_flakiness.sort_by { |e| -e['failure_percentage'].to_f }
  end

  def self.test_regression_reported_issues(error_name, job_name: nil, status: nil)
    # Keys: github_issue, status
    is_known_issue = run_command('./sql_run.sh is_known_issue.sql', args: [error_name])
    is_known_issue.select! { |issue| issue['status'] == status } if status
    is_known_issue.select! { |issue| issue['job_name'] == job_name } if job_name
    is_known_issue.map { |issue| { 'github_issue' => issue['github_issue'], 'status' => issue['status'] } }.uniq
  end

  def self.jobs_last_success
    run_command('./sql_run.sh jobs_last_success.sql')
  end

  def self.jobs_never_passed
    run_command('./sql_run.sh jobs_never_passed.sql')
  end

  def self.jobs_last_success_date(older_than_days: 0)
    # Keys: job_name, last_success
    out = []
    jobs_never_passed.each do |e|
      out << {"job_name" => e["job_name"], "last_success" => "Never"}
    end

    jobs_last_success.each do |e|
      last_success = DateTime.parse(e['last_success_time']) 
      next if last_success > (Date.today - older_than_days)
      out << {"job_name" => e["job_name"], "last_success" => last_success.strftime('%Y-%m-%d')}
    end
    out
  end

  def self.test_regressions_known(sort_by: 'priority')
    out = known_issues(status: 'open')
    out.concat known_issues(status: 'disabled')
    out = out.group_by { |e| e["github_issue"] }.to_a.map { |e| e[1] }
    out.each do |error_list|
      priority = calculate_issue_priority(error_list.first["github_issue"])
      error_list.each do |error|
        error["priority"] = priority
      end
    end

    unless sort_by.nil?
      out.sort_by! { |r| -r.first['priority'] }
    end
    out
  end

  def self.calculate_issue_priority(issue_link)
    issue_entries = run_command('./sql_run.sh get_known_issue_by_url.sql', args: [issue_link])
    calculate_issue_priority_from_entries(issue_entries)
  end

  def self.flakiness_results_by_error(errors)
    errors.uniq.each_with_object({}) do |error_name, results_by_error|
      rows = run_command(
        './sql_run.sh calculate_flakiness_jobs.sql',
        args: [error_name, FLAKY_BUILDS_DEFAULT_RANGE, '']
      )
      results_by_error[error_name] = rows.to_h { |row| [row['job_name'], row] }
    end
  end

  def self.calculate_issue_priority_from_entries(issue_entries, flakiness_by_error: nil)
    issue_entries = issue_entries.uniq { |entry| [entry['error_name'], entry['job_name']] }
    errors = issue_entries.map { |entry| entry['error_name'] }.uniq
    flakiness_by_error ||= flakiness_results_by_error(errors)

    error_score_jobs = Hash.new { |scores, job_name| scores[job_name] = [] }

    issue_entries.each do |entry|
      error_name = entry['error_name']
      job_name = entry['job_name']
      flaky_result = flakiness_by_error.dig(error_name, job_name)
      next if flaky_result.nil?

      # Re-check whether the last three builds failed, even for apparently consistent failures.
      flaky_ratio = flaky_result['failure_percentage'].to_f / 100.0
      job_priority = JOB_PRIORITIES[job_name]
      if job_priority.nil?
        puts "WARNING: No job priority for job #{job_name}. Defaulting to 1"
        job_priority = 1
      end
      job_priority *= 1.5 if flaky_ratio == 1

      error_score_jobs[job_name] << (job_priority * flaky_ratio)
    end

    error_score_jobs.values.sum { |scores| scores.max }.round(3)
  end

  def self.update_issues_priority
    issues = known_issues(status: 'open')
             .reject { |entry| entry['github_issue'].nil? }
             .group_by { |entry| entry['github_issue'] }

    errors_to_score = issues.values
                            .reject { |entries| entries.any? { |entry| entry['error_name'] == BUILD_REGRESSION_ERROR_NAME } }
                            .flat_map { |entries| entries.map { |entry| entry['error_name'] } }
                            .uniq
    flakiness_by_error = flakiness_results_by_error(errors_to_score)

    issues.each do |issue_link, issue_entries|
      is_build_regression_issue = issue_entries.any? { |entry| entry['error_name'] == BUILD_REGRESSION_ERROR_NAME }
      priority = if is_build_regression_issue
                   BUILD_REGRESSION_STATIC_PRIORITY
                 else
                   calculate_issue_priority_from_entries(issue_entries, flakiness_by_error: flakiness_by_error)
                 end
      run_command('./sql_run.sh issue_update_priority.sql', args: [issue_link, priority])
      puts "Updated Priority of: #{issue_link} -> #{priority}"
    end
  end

  def self.add_known_issue(error_name, job_name, github_issue)
    command = "./issue_save_new.sh '#{error_name}' '#{error_name.split('.').first}' '#{job_name}' '#{github_issue}'"
    Open3.popen3(command) do |_, _, _, t|
      t.value.exitstatus
    end
  rescue StandardError => e
    raise BuildfarmToolsError, e
  end

  def self.add_known_build_regression(job_name, github_issue)
    add_known_issue(
      BUILD_REGRESSION_ERROR_NAME,
      job_name,
      github_issue
    )
  end

  def self.run_command(cmd, args: [], keys: [])
    cmd += " '#{args.shift}'" until args.empty?
    begin
      Open3.popen3(cmd) do |_, o, _, _|
        parse_sql_output(o.read.chomp, keys)
      end
    rescue StandardError => e
      raise BuildfarmToolsError, e
    end
  end

  def self.parse_sql_output(output, keys = [])
    # This function parses the output of an SQL query and returns an array of hashes
    # The keys of the hashes are the column names of the SQL query or the keys passed as parameter
    # Note: The SQL query must be formatted using sql_run.sh command

    return [] if output.empty?

    output = output.split("\n")
    output_array = []
    keys = output.shift.split('|') if keys.empty?

    output.each do |line|
      line = line.split('|')
      line_hash = {}
      keys.each_index do |i|
        line_hash[keys[i]] = line[i]
      end
      output_array.append(line_hash)
    end
    output_array
  end

  def self.build_regressions_known_enriched
    known_groups = test_regressions_known
    # Keep only groups that include build_regression errors
    known_groups.select! do |issue_list|
      issue_list.any? { |i| i['error_name'] == BUILD_REGRESSION_ERROR_NAME }
    end

    known_groups.map do |issue_list|
      first = issue_list.first
      # Find an entry within the group that is a build_regression and try to get a reference build
      br_entry = issue_list.find { |i| i['error_name'] == BUILD_REGRESSION_ERROR_NAME } || first
      occ = error_appearances_in_job(br_entry['error_name'], br_entry['job_name'])
      reference = occ.empty? ? nil : occ.first

      {
        'github_issue' => first['github_issue'],
        'reference_build' => reference || { 'job_name' => br_entry['job_name'], 'build_number' => 'N/A', 'build_datetime' => first['created_at'], 'failure_reason' => br_entry['error_name'], 'domain' => first['domain'] },
        'age' => reference && reference['age'] ? reference['age'] : -1,
        'failure_datetime' => reference && reference['build_datetime'] ? reference['build_datetime'] : first['created_at'],
        'errors' => [BUILD_REGRESSION_ERROR_NAME],
        'reports' => issue_list.map { |i| { 'github_issue' => i['github_issue'], 'status' => i['status'] } }.uniq
      }
    end
  end
end
