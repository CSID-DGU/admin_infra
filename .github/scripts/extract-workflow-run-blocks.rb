#!/usr/bin/env ruby
# frozen_string_literal: true

# Extract bash/sh GitHub Actions run steps without a third-party YAML parser.
#
# Psych parses the complete workflow, so YAML indentation, quoted keys, flow
# mappings, and scalar styles cannot hide a run step from this extractor.
# Aliases, duplicate mapping keys, dynamic shells, unsafe inputs, and output
# collisions fail closed.  Each output filename carries its ShellCheck dialect.

require "digest"
require "fileutils"
require "optparse"
require "psych"
require "shellwords"

Entry = Struct.new(
  :source,
  :source_digest,
  :job_index,
  :step_index,
  :dialect,
  :script,
  keyword_init: true
)

def fail!(message)
  raise ArgumentError, message
end

def load_yaml_node(node, source)
  case node
  when Psych::Nodes::Mapping
    result = {}
    node.children.each_slice(2) do |key, value|
      unless key.is_a?(Psych::Nodes::Scalar)
        fail!("#{source}: non-scalar mapping key is unsupported")
      end
      string_key = key.value
      if result.key?(string_key)
        fail!("#{source}: duplicate mapping key: #{string_key.inspect}")
      end
      result[string_key] = load_yaml_node(value, source)
    end
    result
  when Psych::Nodes::Sequence
    node.children.map { |child| load_yaml_node(child, source) }
  when Psych::Nodes::Scalar
    # GitHub's workflow parser treats scalar mapping keys and the fields used
    # here as strings.  Do not use Psych.safe_load: its YAML 1.1 implicit
    # typing collapses distinct valid keys such as "yes" and "true".
    node.value
  when Psych::Nodes::Alias
    fail!("#{source}: YAML aliases are unsupported")
  when Psych::Nodes::Stream, Psych::Nodes::Document
    fail!("#{source}: expected exactly one YAML document") unless node.children.length == 1

    load_yaml_node(node.children.first, source)
  else
    fail!("#{source}: unsupported YAML node: #{node.class}")
  end
end

def mapping(value, context)
  fail!("#{context} must be a mapping") unless value.is_a?(Hash)
  value
end

def optional_mapping(parent, key, context)
  return nil unless parent.key?(key)

  mapping(parent[key], "#{context}.#{key}")
end

def scalar_string(value, context)
  fail!("#{context} must be a string") unless value.is_a?(String)
  fail!("#{context} must not be empty") if value.empty?
  value
end

def default_shell(container, context)
  defaults = optional_mapping(container, "defaults", context)
  return nil unless defaults

  run = optional_mapping(defaults, "run", "#{context}.defaults")
  return nil unless run&.key?("shell")

  scalar_string(run["shell"], "#{context}.defaults.run.shell")
end

def runner_default_shell(job)
  labels = case job["runs-on"]
           when String
             [job["runs-on"]]
           when Array
             job["runs-on"].select { |label| label.is_a?(String) }
           when Hash
             configured = job["runs-on"]["labels"]
             configured.is_a?(Array) ? configured : [configured].compact
           else
             []
           end
  labels.any? do |label|
    normalized = label.to_s.downcase
    normalized == "windows" || normalized.start_with?("windows-")
  end ? "pwsh" : "bash"
end

def shell_dialect(shell, context)
  shell = scalar_string(shell, context)
  fail!("#{context} cannot be dynamic") if shell.include?("${{")

  words = Shellwords.split(shell)
  fail!("#{context} is malformed") if words.empty?
  executable = File.basename(words.first)
  return executable if %w[bash sh].include?(executable)

  nil
rescue ArgumentError => error
  raise if error.message.start_with?(context)

  fail!("#{context} is malformed: #{error.message}")
end

def sanitize_expressions(script)
  output = +""
  remaining = script
  loop do
    start = remaining.index("${{")
    unless start
      output << remaining
      return output
    end
    finish = remaining.index("}}", start)
    unless finish
      output << remaining
      return output
    end
    finish += 2
    output << remaining[0...start]
    output << ("_" * remaining[start...finish].bytesize)
    remaining = remaining[finish..]
  end
end

def collect_entries(source)
  stat = File.lstat(source)
  fail!("unsafe workflow input: #{source}") if stat.symlink? || !stat.file?

  yaml = File.read(source, encoding: "UTF-8")
  syntax_tree = Psych.parse_stream(yaml, filename: source)
  workflow = load_yaml_node(syntax_tree, source)
  workflow = mapping(workflow, source)
  fail!("#{source}.jobs is required") unless workflow.key?("jobs")
  jobs = mapping(workflow["jobs"], "#{source}.jobs")
  workflow_shell = default_shell(workflow, source)
  source_digest = Digest::SHA256.hexdigest(File.expand_path(source))[0, 16]
  entries = []

  jobs.each_with_index do |(job_name, raw_job), job_index|
    job = mapping(raw_job, "#{source}.jobs.#{job_name}")
    job_shell = default_shell(job, "#{source}.jobs.#{job_name}")
    next unless job.key?("steps")

    steps = job["steps"]
    fail!("#{source}.jobs.#{job_name}.steps must be a sequence") unless steps.is_a?(Array)
    steps.each_with_index do |raw_step, step_index|
      step = mapping(raw_step, "#{source}.jobs.#{job_name}.steps[#{step_index}]")
      next unless step.key?("run")

      run = scalar_string(step["run"], "#{source}.jobs.#{job_name}.steps[#{step_index}].run")
      shell = if step.key?("shell")
                step["shell"]
              else
                job_shell || workflow_shell || runner_default_shell(job)
              end
      dialect = shell_dialect(
        shell,
        "#{source}.jobs.#{job_name}.steps[#{step_index}].shell"
      )
      next unless dialect

      prefix = dialect == "bash" ? "set -eo pipefail\n" : "set -e\n"
      entries << Entry.new(
        source: source,
        source_digest: source_digest,
        job_index: job_index,
        step_index: step_index,
        dialect: dialect,
        script: prefix + sanitize_expressions(run) + "\n"
      )
    end
  end
  entries
rescue Errno::ENOENT, Errno::EACCES => error
  fail!("unsafe workflow input: #{source}: #{error.message}")
end

def safe_name(value)
  value.gsub(/[^A-Za-z0-9_.-]/, "_")
end

def destination_name(entry)
  format(
    "%<source>s-%<digest>s-job-%<job>03d-step-%<step>03d--%<dialect>s.sh",
    source: safe_name(File.basename(entry.source)),
    digest: entry.source_digest,
    job: entry.job_index + 1,
    step: entry.step_index + 1,
    dialect: entry.dialect
  )
end

options = {}
parser = OptionParser.new do |arguments|
  arguments.on("--output-dir DIRECTORY") { |directory| options[:output_dir] = directory }
end

begin
  workflows = parser.parse(ARGV)
  fail!("--output-dir is required") unless options[:output_dir]
  fail!("at least one workflow is required") if workflows.empty?

  output_dir = options[:output_dir]
  FileUtils.mkdir_p(output_dir)
  output_stat = File.lstat(output_dir)
  fail!("unsafe output directory: #{output_dir}") if output_stat.symlink? || !output_stat.directory?
  fail!("output directory is not empty: #{output_dir}") unless Dir.empty?(output_dir)

  entries = workflows.flat_map { |workflow| collect_entries(workflow) }
  fail!("no bash-compatible run scripts were extracted") if entries.empty?

  destinations = entries.map { |entry| destination_name(entry) }
  duplicate = destinations.tally.find { |_name, count| count > 1 }
  fail!("output destination collision: #{duplicate.first}") if duplicate

  entries.zip(destinations).each do |entry, name|
    destination = File.join(output_dir, name)
    File.open(destination, File::WRONLY | File::CREAT | File::EXCL, 0o600) do |file|
      file.write(entry.script)
    end
  end

  bash_count = entries.count { |entry| entry.dialect == "bash" }
  sh_count = entries.count { |entry| entry.dialect == "sh" }
  puts "extracted_bash_run_script_count=#{bash_count}"
  puts "extracted_sh_run_script_count=#{sh_count}"
rescue Psych::Exception, OptionParser::ParseError, ArgumentError, SystemCallError => error
  warn "extract-workflow-run-blocks: #{error.message}"
  exit 1
end
