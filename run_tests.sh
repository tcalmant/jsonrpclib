#!/bin/bash
#
# Script to execute tests in Docker / CI / UV environment
#

if [ -z "$UV" ]
then
    echo "UV is not set"
else
    echo "Using UV at $UV"
fi

run_pip_install() {
    if [ -z "$UV" ]
    then
        pip install "$@"
        return $?
    else
        uv pip install "$@"
        return $?
    fi
}

run_pip_uninstall() {
    if [ -z "$UV" ]
    then
        pip uninstall -y "$@"
        return $?
    else
        uv pip uninstall "$@"
        return $?
    fi
}

run_coverage() {
    if [ -z "$UV" ]
    then
        coverage "$@"
        return $?
    else
        uv run coverage "$@"
        return $?
    fi
}

run_lib_tests() {
    export JSONRPCLIB_TEST_EXPECTED_LIB="$1"
    run_pip_install "$2"
    if [ $? -ne 0 ]
    then
        echo "Failed to install $2"
        return 0
    fi

    # The whole suite: the behaviour must not depend on the library
    run_coverage run -m pytest "${EXTRA_ARGS[@]}"
    rc=$?
    run_pip_uninstall "$2"
    return $rc
}

run_python() {
    if [ -z "$UV" ]
    then
        python "$@"
        return $?
    else
        uv run python "$@"
        return $?
    fi
}

# test_pydantic.py and test_typed.py use type annotations and test_aio.py
# uses async/await, so they cannot even be imported on Python 2 (SyntaxError).
# On Python 3 they self-skip when Pydantic is missing or the Python version is
# too old, so it is always safe to collect them there.
python_is_py3() {
    run_python -c 'import sys; sys.exit(0 if sys.version_info[0] >= 3 else 1)' \
        >/dev/null 2>&1
}

# cjson and simplejson are only tested before Python 3.15 (see the changelog).
python_before_3_15() {
    run_python \
        -c 'import sys; sys.exit(0 if sys.version_info[:2] < (3, 15) else 1)' \
        >/dev/null 2>&1
}

echo "Installing dependencies..."
run_pip_install pytest coverage || exit 1
export COVERAGE_PROCESS_START=".coveragerc"

if python_is_py3
then
    echo "Trying to install Pydantic for its tests..."
    if run_pip_install pydantic
    then
        echo "Pydantic installed: including its tests"
    else
        echo "Pydantic unavailable here: its tests will self-skip"
    fi
    EXTRA_ARGS=()
    REPORT_ARGS=()
else
    echo "Python 2: ignoring the Pydantic, typed and asyncio tests (Python 3 syntax)"
    EXTRA_ARGS=("--ignore" "tests/test_pydantic.py" "--ignore" "tests/test_typed.py"
        "--ignore" "tests/test_aio.py")
    # The report parses every module of the package: aio.py is Python 3 only
    REPORT_ARGS=("--omit" "jsonrpclib/aio.py")
fi

echo "Initial tests..."
export JSONRPCLIB_TEST_EXPECTED_LIB=json
run_coverage run -m pytest "${EXTRA_ARGS[@]}" || exit 1

echo "orJson tests..."
# Older versions are ignored by jsonlib (see OrJsonHandler)
run_lib_tests orjson "orjson>=3.6.6" || exit 1

echo "uJson tests..."
run_lib_tests ujson ujson || exit 1

if python_before_3_15
then
    echo "cJson tests..."
    run_lib_tests cjson python-cjson || exit 1

    echo "simplejson tests..."
    run_lib_tests simplejson simplejson || exit 1
else
    echo "Ignoring cjson and simplejson tests: Python 3.15+ is not supported."
fi


echo "Combine results..."
run_coverage combine || exit $?
run_coverage report "${REPORT_ARGS[@]}"
